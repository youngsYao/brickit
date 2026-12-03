"""Bounded local jobs with real subprocess cancellation, per-user isolation and disk recovery."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import uuid
from pathlib import Path

from .config import ROOT, Settings
from .mesh_assets import MeshStorageError, PostgresMeshStore
from .schemas import GenerationRequest
from .storage import TERMINAL, JobStore, atomic_json, now

ARTIFACTS = {"build.ldr", "build.py", "report.json", "build.png"}
REFERENCE_ARTIFACTS = {"reference.png", "reference-front.png", "reference-side.png",
                       "reference-rear.png", "reference-perspective.png", "reference.json"}


class ServiceError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        self.code, self.message, self.status = code, message, status


class JobManager:
    def __init__(self, settings: Settings, *, mesh_store: PostgresMeshStore | None = None):
        self.settings = settings
        meshes = mesh_store or PostgresMeshStore.for_url(settings.parts_database_url, settings=settings)
        self.store = JobStore(settings.records_dir, mesh_store=meshes)
        self.tasks: dict[str, asyncio.Task] = {}
        self.task_owners: dict[str, str | None] = {}
        self.processes: dict[str, asyncio.subprocess.Process] = {}
        self._job_runtime: dict[str, tuple[Settings, dict[str, str] | None]] = {}

    async def start(self) -> None:
        self.store.recover()

    def has_active_for_user(self, user_id: str) -> bool:
        return any(
            not task.done() and self.task_owners.get(job_id) in {user_id, None}
            for job_id, task in self.tasks.items()
        )

    @staticmethod
    def _public_record(record: dict) -> dict:
        if "userId" not in record:
            return record
        copy = dict(record)
        copy.pop("userId", None)
        return copy

    async def create(
        self,
        request: GenerationRequest,
        *,
        user_id: str | None = None,
        runtime_settings: Settings | None = None,
        worker_env: dict[str, str] | None = None,
        has_builder_key: bool | None = None,
        has_image_key: bool | None = None,
        has_vision_key: bool | None = None,
    ) -> dict:
        effective = runtime_settings or self.settings
        if sum(not task.done() for task in self.tasks.values()) >= effective.max_active:
            raise ServiceError("BUSY", "本地已有生成任务，请等待完成或取消后重试。", 429)
        cap_kwargs: dict[str, bool | None] = {
            "has_builder_key": has_builder_key,
            "has_image_key": has_image_key,
        }
        if has_vision_key is not None:
            cap_kwargs["has_vision_key"] = has_vision_key
        capability = await asyncio.to_thread(effective.capabilities_with_keys, **cap_kwargs)
        if not capability["available"]:
            raise ServiceError("GENERATION_UNAVAILABLE", capability["reason"], 503)
        use_references = effective.reference_images_enabled and bool(effective.image_model)
        if request.image is None and not use_references:
            raise ServiceError("REFERENCE_MODEL_REQUIRED", "当前未启用多视角生图，请先上传参考图片再开始生成。", 422)
        try:
            image = await asyncio.to_thread(request.decode_image, effective.max_image_bytes) if request.image else None
        except ValueError as exc:
            raise ServiceError("INVALID_IMAGE", str(exc), 422) from exc
        # Image decoding yields to the event loop. Recheck before reserving a slot.
        if sum(not task.done() for task in self.tasks.values()) >= effective.max_active:
            raise ServiceError("BUSY", "本地已有生成任务，请稍后重试。", 429)
        job_id = uuid.uuid4().hex
        path = self.store.path(job_id)
        path.mkdir(mode=0o700)
        if image is not None:
            (path / "input.png").write_bytes(image)
        atomic_json(path / "request.json", request.model_dump(exclude={"image"}))
        message = "任务已提交，正在准备多视角参考图。" if use_references else "任务已提交，正在准备 BrickWright。"
        record = {"id": job_id, "status": "queued", "stage": "queued", "message": message,
                  "createdAt": now(), "updatedAt": now(),
                  "events": [{"stage": "queued", "message": message, "at": now()}]}
        if user_id is not None:
            record["userId"] = user_id
        self.store.save(job_id, record)
        self._job_runtime[job_id] = (effective, worker_env)
        self.task_owners[job_id] = user_id
        task = asyncio.create_task(self._run(job_id))
        self.tasks[job_id] = task

        def _cleanup(_task: asyncio.Task, jid: str = job_id) -> None:
            self.tasks.pop(jid, None)
            self.task_owners.pop(jid, None)
            self._job_runtime.pop(jid, None)

        task.add_done_callback(_cleanup)
        return self._public_record(record)

    async def _run(self, job_id: str) -> None:
        effective, worker_env = self._job_runtime.pop(job_id, (self.settings, None))
        process = None
        try:
            creation = asyncio.create_task(asyncio.create_subprocess_exec(
                sys.executable, "-m", "server.worker", str(self.store.path(job_id)),
                cwd=str(ROOT), env=worker_env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True, limit=1024 * 1024,
            ))
            try:
                process = await asyncio.shield(creation)
            except asyncio.CancelledError:
                # Cancellation during OS process creation must still recover its
                # handle, otherwise an already-started paid run could be orphaned.
                process = await creation
                raise
            self.processes[job_id] = process
            use_references = effective.reference_images_enabled and bool(effective.image_model)
            stage = "referencing" if use_references else "generating"
            self.store.update(job_id, stage, "正在启动多视角参考图生成。" if use_references else "正在启动照片分析和积木生成。")
            await asyncio.wait_for(self._watch(job_id, process), timeout=effective.timeout)
            outcome_path = self.store.path(job_id) / "outcome.json"
            outcome = json.loads(outcome_path.read_text()) if outcome_path.is_file() else {}
            complete = outcome.get("ok") is True and process.returncode == 0
            if complete:
                path = self.store.path(job_id)
                complete = (path / "project.json").is_file() and all((path / "artifacts" / n).is_file() for n in ARTIFACTS)
            if complete:
                if effective.parts_backend == "postgres":
                    await asyncio.to_thread(self.store.compact_project, job_id)
                self.store.update(job_id, "completed", "模型已完成并通过 BrickLayer 校验。")
            else:
                code = outcome.get("code", "WORKER_FAILED")
                message = outcome.get("message", "生成进程未完成，请重试。")
                self.store.update(job_id, "failed", message, error={"code": code, "message": message})
        except asyncio.TimeoutError:
            self.store.update(job_id, "failed", "生成时间超过限制，任务已停止。", error={"code": "TIMEOUT", "message": "请尝试更小尺寸或更清晰的照片。"})
        except asyncio.CancelledError:
            self.store.update(job_id, "cancelled", "生成已取消。")
            raise
        except Exception:
            self.store.update(job_id, "failed", "生成服务暂时无法完成任务。", error={"code": "INTERNAL_ERROR", "message": "请检查本地服务配置后重试。"})
        finally:
            if process:
                await self._terminate(process)
            self.processes.pop(job_id, None)

    async def _watch(self, job_id: str, process: asyncio.subprocess.Process) -> None:
        assert process.stdout
        while line := await process.stdout.readline():
            try:
                value = json.loads(line)
                if value.get("brickItEvent") is True and value.get("stage") in {"referencing", "generating", "validating", "rendering"}:
                    self.store.update(job_id, value["stage"], str(value["message"])[:500])
            except (ValueError, AttributeError, KeyError):
                pass  # SDK logging is deliberately not part of the public API.
        await process.wait()

    @staticmethod
    async def _terminate(process: asyncio.subprocess.Process) -> None:
        # Kill the whole session, including SDK validation/render subprocesses.
        # A parent may exit before its children: still signal the process group.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except asyncio.TimeoutError:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()

    def get(self, job_id: str, *, include_result: bool = True, user_id: str | None = None) -> dict:
        try:
            record = self.store.read(job_id, include_result=include_result)
            if user_id is not None and record.get("userId") != user_id:
                raise ServiceError("NOT_FOUND", "找不到这个生成任务。", 404)
            path = self.store.path(job_id)
            if (path / "reference.json").is_file() and all((path / name).is_file() for name in REFERENCE_ARTIFACTS):
                # Construct URLs from an allowlist, never from provider metadata.
                metadata = json.loads((path / "reference.json").read_text())
                prefix = f"/api/generations/{job_id}/artifacts/"
                record["referenceImages"] = {"ready": True, "model": metadata.get("model", ""),
                    "sheetUrl": prefix + "reference.png", "synthetic": True,
                    "views": [{"id": key, "label": label, "url": prefix + f"reference-{key}.png"}
                              for key, label in (("front", "正面"), ("side", "侧面"), ("rear", "背面"), ("perspective", "透视"))]}
            return self._public_record(record)
        except KeyError as exc:
            raise ServiceError("NOT_FOUND", "找不到这个生成任务。", 404) from exc
        except MeshStorageError:
            raise ServiceError("MESH_STORAGE_UNAVAILABLE", "暂时无法读取这个模型的零件网格，请检查 PostgreSQL 连接后重试。", 503) from None

    async def cancel(self, job_id: str, *, user_id: str | None = None) -> dict:
        record = self.get(job_id, include_result=False, user_id=user_id)
        task = self.tasks.get(job_id)
        if record["status"] not in TERMINAL:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self.store.update(job_id, "cancelled", "生成已取消。")
        return await asyncio.to_thread(self.get, job_id, user_id=user_id)

    def artifact(self, job_id: str, name: str, *, user_id: str | None = None) -> Path:
        record = self.get(job_id, include_result=False, user_id=user_id)
        if name in REFERENCE_ARTIFACTS and record.get("referenceImages", {}).get("ready"):
            return self.store.path(job_id) / name
        if name not in ARTIFACTS or record["status"] != "completed":
            raise ServiceError("NOT_FOUND", "该下载文件不存在或模型尚未完成。", 404)
        path = self.store.path(job_id) / "artifacts" / name
        if not path.is_file():
            raise ServiceError("NOT_FOUND", "下载文件已不存在，请重新生成。", 404)
        return path

    async def close(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
