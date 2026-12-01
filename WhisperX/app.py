import atexit
import asyncio
from contextlib import asynccontextmanager
import multiprocessing
import os
import queue
import secrets
import shutil
import tempfile
import threading
import time

from faster_whisper import WhisperModel
from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from models_config import BAKED_MODELS, ensure_baked_model

PRELOAD_ENABLED = os.getenv("WHISPERX_PRELOAD", "false").lower() == "true"

CUDA_ERROR_MARKERS = (
    "cuda",
    "cublas",
    "cudnn",
    "out of memory",
    "invalid device",
    "illegal memory access",
    "device-side assert",
    "parallel_for failed",
)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, value)


def is_cuda_error(message: str) -> bool:
    lowered = (message or "").lower()
    return any(marker in lowered for marker in CUDA_ERROR_MARKERS)


def build_transcribe_options(language: str | None) -> dict:
    return {
        "language": language or None,
        "beam_size": _env_int("WHISPERX_BEAM_SIZE", 1, minimum=1),
        "best_of": _env_int("WHISPERX_BEST_OF", 1, minimum=1),
        "vad_filter": _env_bool("WHISPERX_VAD_FILTER", True),
        "condition_on_previous_text": _env_bool("WHISPERX_CONDITION_ON_PREVIOUS_TEXT", False),
    }


@asynccontextmanager
async def lifespan(_app):
    try:
        if PRELOAD_ENABLED:
            await asyncio.to_thread(inference_process.preload)
        yield
    finally:
        inference_process.stop()


app = FastAPI(lifespan=lifespan)
model_token = os.getenv("ASR_WHISPERX_TOKEN", "").strip()
if not model_token:
    raise RuntimeError("ASR_WHISPERX_TOKEN is required")

MODEL_REGISTRY = {}
MODEL_LOCK = threading.Lock()
CANCEL_TOMBSTONE_TTL = 10 * 60
MAX_CANCEL_TOMBSTONES = 1024


class TranscriptionCancelled(Exception):
    pass


class TranscriptionBusy(Exception):
    pass


class TranscriptionUnavailable(Exception):
    pass


def load_model(
    name: str,
    device: str | None = None,
    compute_type: str | None = None,
    cpu_threads: int | None = None,
):
    """Lazily load a faster-whisper model and cache it. Unknown or unloadable names
    raise so the caller can return a clear error instead of a 500."""
    ensure_baked_model(name)

    target_device = device or os.getenv("WHISPERX_DEVICE", "cuda")
    target_compute_type = compute_type or os.getenv("WHISPERX_COMPUTE_TYPE", "float16")
    cache_key = (name, target_device, target_compute_type)

    with MODEL_LOCK:
        if cache_key in MODEL_REGISTRY:
            return MODEL_REGISTRY[cache_key]

        # Clear previous models to release VRAM/RAM before loading a new one
        MODEL_REGISTRY.clear()
        import gc
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass

        model_kwargs = {
            "device": target_device,
            "compute_type": target_compute_type,
            "download_root": os.getenv("HF_HOME", "/root/.cache/huggingface"),
            "local_files_only": True if os.getenv("HF_HUB_OFFLINE") == "1" else False,
        }
        if target_device.lower() == "cpu":
            resolved_threads = (
                cpu_threads
                if cpu_threads is not None
                else _env_int("WHISPERX_CPU_THREADS", 4, minimum=0)
            )
            model_kwargs["cpu_threads"] = resolved_threads

        try:
            model = WhisperModel(name, **model_kwargs)
        except Exception as exc:
            raise ValueError(f"cannot load model '{name}': {exc}") from exc
        MODEL_REGISTRY[cache_key] = model
        return model


def inference_worker(command_queue, result_queue):
    while True:
        command = command_queue.get()
        if command is None:
            return

        task_id = command["task_id"]
        try:
            if command.get("device") is not None:
                model = load_model(
                    command["model"],
                    device=command["device"],
                    compute_type=command.get("compute_type"),
                    cpu_threads=command.get("cpu_threads"),
                )
            else:
                model = load_model(command["model"])
            result_queue.put({
                "task_id": task_id,
                "status": "model_loaded",
                "model": command["model"],
            })
            if command.get("operation") == "preload":
                result_queue.put({
                    "task_id": task_id,
                    "status": "completed",
                    "model": command["model"],
                    "payload": None,
                })
                continue
            segments_iter, info = model.transcribe(
                command["audio_path"],
                **build_transcribe_options(command["language"]),
            )
            segments = [
                {
                    "start": round(s.start, 3),
                    "end": round(s.end, 3),
                    "text": s.text.strip(),
                }
                for s in segments_iter
            ]
            text = " ".join(s["text"] for s in segments)
            payload = {"text": text}
            if command["response_format"] != "json":
                payload.update({
                    "language": getattr(info, "language", None),
                    "segments": segments,
                })
            result_queue.put({
                "task_id": task_id,
                "status": "completed",
                "model": command["model"],
                "payload": payload,
            })
        except ValueError as exc:
            result_queue.put({
                "task_id": task_id,
                "status": "invalid_model",
                "error": str(exc),
            })
        except Exception as exc:
            result_queue.put({
                "task_id": task_id,
                "status": "failed",
                "error": str(exc),
            })


class InferenceProcess:
    def __init__(self):
        self.context = multiprocessing.get_context("spawn")
        self.state_lock = threading.Lock()
        self.run_lock = threading.Lock()
        self.process = None
        self.command_queue = None
        self.result_queue = None
        self.generation = 0
        self.cancel_epoch = 0
        self.active_task_id = None
        self.active_task_done = None
        self.loaded_model = None
        self.fallback_model = None
        self.cancelled_task_ids = {}

    def preload(self):
        return self._execute({
            "operation": "preload",
            "model": os.getenv("WHISPERX_MODEL", "large-v3"),
        }, wait=True)

    def transcribe(self, task_id, audio_path, model, language, response_format):
        return self._execute({
            "task_id": task_id,
            "audio_path": audio_path,
            "model": model,
            "language": language,
            "response_format": response_format,
        })

    def _should_fallback_to_cpu(self, command, error_message: str) -> bool:
        if command.get("operation") == "preload":
            return False
        if not _env_bool("WHISPERX_CPU_FALLBACK", True):
            return False
        if os.getenv("WHISPERX_DEVICE", "cuda").strip().lower() == "cpu":
            return False
        return is_cuda_error(error_message)

    def _execute(self, command, wait=False):
        if not self.run_lock.acquire(blocking=wait):
            raise TranscriptionBusy("another transcription is already running")

        task_done = None
        command_queue = None
        result_queue = None
        cancel_epoch = None
        cancelled = False
        schedule_restore = False
        is_preload = command.get("operation") == "preload"

        try:
            task_id, cancel_epoch, command_queue, result_queue, task_done = self._prepare_task(
                command.get("task_id"), preload=is_preload
            )
            command_queue.put({**command, "task_id": task_id})
            try:
                result = self._wait_for_result(task_id, cancel_epoch, result_queue)
            except RuntimeError as exc:
                if self._is_cancelled(cancel_epoch):
                    raise TranscriptionCancelled("transcription was cancelled") from exc
                if is_preload:
                    raise

                error_message = str(exc)
                worker_dead = self._is_process_dead()
                cuda_failure = is_cuda_error(error_message)
                if not worker_dead and not cuda_failure:
                    raise

                print(f"[WhisperX] Recycling inference process after failure: {error_message}")
                self._recycle_process()
                command_queue = None
                result_queue = None

                if not self._should_fallback_to_cpu(command, error_message):
                    schedule_restore = PRELOAD_ENABLED
                    raise

                try:
                    result = self._run_cpu_fallback(command, task_id, cancel_epoch, error_message)
                except RuntimeError:
                    if not self._is_cancelled(cancel_epoch):
                        schedule_restore = PRELOAD_ENABLED
                    raise

                if PRELOAD_ENABLED and not self._is_cancelled(cancel_epoch):
                    self._restore_resident_model_unlocked(cancel_epoch)
        finally:
            if cancel_epoch is not None:
                with self.state_lock:
                    cancelled = self.cancel_epoch != cancel_epoch
                    if not cancelled and self.active_task_id == task_id:
                        self.active_task_id = None
                        self.active_task_done = None
                if cancelled:
                    self._close_queue(command_queue)
                    self._close_queue(result_queue)
                task_done.set()
            self.run_lock.release()
            if schedule_restore and not cancelled:
                self.schedule_preload_restore()

        if cancelled:
            raise TranscriptionCancelled("transcription was cancelled")
        return result

    def _run_cpu_fallback(self, command, task_id, cancel_epoch, original_error: str):
        cpu_compute_type = os.getenv("WHISPERX_CPU_COMPUTE_TYPE", "int8")
        cpu_threads = _env_int("WHISPERX_CPU_THREADS", 4, minimum=0)
        print(
            f"[WhisperX] Falling back to CPU ({cpu_compute_type}, threads={cpu_threads}) "
            f"for model {command['model']} after CUDA error: {original_error}"
        )

        with self.state_lock:
            if self.cancel_epoch != cancel_epoch or task_id in self.cancelled_task_ids:
                raise TranscriptionCancelled("transcription was cancelled")
            self._start_process()
            self.fallback_model = command["model"]
            fallback_cmd_queue = self.command_queue
            fallback_res_queue = self.result_queue

        try:
            fallback_cmd_queue.put({
                **command,
                "task_id": task_id,
                "device": "cpu",
                "compute_type": cpu_compute_type,
                "cpu_threads": cpu_threads,
            })
            return self._wait_for_result(task_id, cancel_epoch, fallback_res_queue)
        finally:
            if self._is_cancelled(cancel_epoch):
                self._close_queue(fallback_cmd_queue)
                self._close_queue(fallback_res_queue)
            else:
                self._recycle_process()

    def _restore_resident_model_unlocked(self, cancel_epoch):
        preload_model = os.getenv("WHISPERX_MODEL", "large-v3")
        restore_task_id = f"restore-{secrets.token_hex(8)}"
        print(f"[WhisperX] Restoring resident GPU model '{preload_model}' after CPU fallback...")
        with self.state_lock:
            if self.cancel_epoch != cancel_epoch:
                return
            self.active_task_id = None
            self._start_process()
            restore_cmd_queue = self.command_queue
            restore_res_queue = self.result_queue

        try:
            restore_cmd_queue.put({
                "task_id": restore_task_id,
                "operation": "preload",
                "model": preload_model,
            })
            self._wait_for_result(restore_task_id, cancel_epoch, restore_res_queue)
            print(f"[WhisperX] Resident GPU model '{preload_model}' restored.")
        except Exception as exc:
            print(f"[WhisperX] Warning: failed to restore resident GPU model '{preload_model}': {exc}")
            if self._is_cancelled(cancel_epoch):
                self._close_queue(restore_cmd_queue)
                self._close_queue(restore_res_queue)
            else:
                self._recycle_process()

    def schedule_preload_restore(self):
        def _restore():
            try:
                self.preload()
            except Exception as exc:
                print(f"[WhisperX] Background resident model restore failed: {exc}")

        threading.Thread(target=_restore, daemon=True).start()

    def _is_cancelled(self, cancel_epoch) -> bool:
        with self.state_lock:
            return self.cancel_epoch != cancel_epoch

    def _is_process_dead(self) -> bool:
        with self.state_lock:
            return self.process is None or not self.process.is_alive()

    def _recycle_process(self):
        with self.state_lock:
            process = self.process
            command_queue = self.command_queue
            result_queue = self.result_queue
            self.process = None
            self.command_queue = None
            self.result_queue = None
            self.loaded_model = None
            self.fallback_model = None
            self.generation += 1
        if process is not None:
            self._terminate_process(process)
        self._close_queue(command_queue)
        self._close_queue(result_queue)

    def cancel(self, task_id):
        task_done = None
        with self.state_lock:
            self._record_cancelled_task(task_id)
            if self.active_task_id is None or self.process is None:
                return "accepted"
            if not secrets.compare_digest(self.active_task_id, task_id):
                return "accepted"
            process = self.process
            task_done = self.active_task_done
            self.process = None
            self.command_queue = None
            self.result_queue = None
            self.active_task_id = None
            self.active_task_done = None
            self.loaded_model = None
            self.fallback_model = None
            self.generation += 1
            self.cancel_epoch += 1
            self._terminate_process(process)
        if task_done is not None and not task_done.wait(timeout=10):
            raise RuntimeError("timed out waiting for cancelled transcription cleanup")
        return "cancelled"

    def stop(self):
        with self.state_lock:
            process = self.process
            command_queue = self.command_queue
            result_queue = self.result_queue
            self.process = None
            self.command_queue = None
            self.result_queue = None
            self.active_task_id = None
            self.active_task_done = None
            self.loaded_model = None
            self.fallback_model = None
            self.generation += 1
            self.cancel_epoch += 1
            if process is not None:
                self._terminate_process(process)
            self._close_queue(command_queue)
            self._close_queue(result_queue)

    def loaded_models(self):
        with self.state_lock:
            if self.process is None or not self.process.is_alive():
                return []
            if self.loaded_model is not None:
                return [self.loaded_model]
            if self.fallback_model is not None:
                return [self.fallback_model]
            return []

    def _prepare_task(self, task_id=None, preload=False):
        with self.state_lock:
            task_id = task_id or secrets.token_hex(16)
            self._prune_cancelled_tasks()
            if task_id in self.cancelled_task_ids:
                raise TranscriptionCancelled("transcription was cancelled before execution")
            if PRELOAD_ENABLED and not preload and (
                self.process is None or not self.process.is_alive() or self.loaded_model is None
            ):
                raise TranscriptionUnavailable("the resident model is not ready")
            if self.process is None or not self.process.is_alive():
                self._start_process()
            self.active_task_id = task_id
            self.active_task_done = threading.Event()
            return task_id, self.cancel_epoch, self.command_queue, self.result_queue, self.active_task_done

    def _record_cancelled_task(self, task_id):
        self._prune_cancelled_tasks()
        self.cancelled_task_ids[task_id] = time.monotonic() + CANCEL_TOMBSTONE_TTL
        while len(self.cancelled_task_ids) > MAX_CANCEL_TOMBSTONES:
            oldest_task_id = min(self.cancelled_task_ids, key=self.cancelled_task_ids.get)
            del self.cancelled_task_ids[oldest_task_id]

    def _prune_cancelled_tasks(self):
        now = time.monotonic()
        expired_task_ids = [
            task_id
            for task_id, expires_at in self.cancelled_task_ids.items()
            if expires_at <= now
        ]
        for task_id in expired_task_ids:
            del self.cancelled_task_ids[task_id]

    def _start_process(self):
        self.command_queue = self.context.Queue()
        self.result_queue = self.context.Queue()
        self.process = self.context.Process(
            target=inference_worker,
            args=(self.command_queue, self.result_queue),
            daemon=True,
        )
        self.process.start()
        self.generation += 1
        self.loaded_model = None

    def _wait_for_result(self, task_id, cancel_epoch, result_queue):
        while True:
            try:
                result = result_queue.get(timeout=0.2)
            except queue.Empty:
                with self.state_lock:
                    if self.cancel_epoch != cancel_epoch:
                        raise TranscriptionCancelled("transcription was cancelled")
                    if self.process is None or not self.process.is_alive():
                        raise RuntimeError("inference process exited unexpectedly")
                continue

            if result["task_id"] != task_id:
                continue
            with self.state_lock:
                if self.cancel_epoch != cancel_epoch:
                    raise TranscriptionCancelled("transcription was cancelled")
                if result["status"] == "model_loaded":
                    self.loaded_model = result["model"]
                    continue
                if result["status"] == "invalid_model":
                    raise ValueError(result["error"])
                if result["status"] == "failed":
                    raise RuntimeError(result["error"])
                self.loaded_model = result["model"]
                return result["payload"]

    @staticmethod
    def _terminate_process(process):
        if not process.is_alive():
            process.join()
            return
        process.terminate()
        process.join(timeout=10)
        if process.is_alive():
            process.kill()
            process.join()

    @staticmethod
    def _close_queue(process_queue):
        if process_queue is None:
            return
        try:
            process_queue.close()
            process_queue.join_thread()
        except (OSError, ValueError) as exc:
            print(f"[WhisperX] Failed to close inference queue: {exc}")


inference_process = InferenceProcess()
atexit.register(inference_process.stop)


@app.middleware("http")
async def require_model_token(request: Request, call_next):
    if request.url.path == "/health" or request.url.path.startswith("/v1/"):
        expected = f"Bearer {model_token}"
        authorization = request.headers.get("Authorization", "")
        if not secrets.compare_digest(authorization, expected):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


@app.get("/health")
def health():
    loaded = inference_process.loaded_models()
    if PRELOAD_ENABLED and not loaded:
        return JSONResponse(status_code=503, content={"status": "loading", "models_loaded": []})
    return {"status": "ok", "models_loaded": loaded}


@app.get("/v1/models")
def list_models():
    loaded = set(inference_process.loaded_models())
    data = []
    for name in BAKED_MODELS:
        data.append({
            "id": name,
            "object": "model",
            "owned_by": "whisperx",
            "baked": True,
            "loaded": name in loaded,
        })
    return {"object": "list", "data": data}


@app.post("/v1/cancel")
def cancel(background_tasks: BackgroundTasks, x_task_id: str = Header(default="", alias="X-Task-Id")):
    if not x_task_id:
        raise HTTPException(status_code=400, detail="task ID is required")
    status = inference_process.cancel(x_task_id)
    if PRELOAD_ENABLED and status == "cancelled":
        background_tasks.add_task(inference_process.preload)
    status_code = 200 if status == "cancelled" else 202
    return JSONResponse(
        status_code=status_code,
        content={"status": status, "id": x_task_id},
    )


@app.post("/v1/audio/transcriptions")
def transcribe(
    file: UploadFile = File(...),
    model: str = Form(default=""),
    language: str = Form(default=""),
    response_format: str = Form(default="json"),
    x_task_id: str = Header(default="", alias="X-Task-Id"),
):
    model_name = model or os.getenv("WHISPERX_MODEL", "large-v3")
    try:
        ensure_baked_model(model_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    print(f"[WhisperX] Received transcription request. Model: {model_name}, File: {file.filename}, Language: {language or 'auto'}")
    start_time = time.time()

    with tempfile.NamedTemporaryFile(suffix=os.path.splitext(file.filename or "audio")[1]) as audio_file:
        shutil.copyfileobj(file.file, audio_file)
        audio_file.flush()
        print(f"[WhisperX] Saved temp audio file: {audio_file.name}. Starting transcription...")
        try:
            result = inference_process.transcribe(
                x_task_id,
                audio_file.name,
                model_name,
                language,
                response_format,
            )
        except TranscriptionBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except TranscriptionUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except TranscriptionCancelled as exc:
            raise HTTPException(status_code=499, detail=str(exc)) from exc
        except ValueError as exc:
            print(f"[WhisperX] Error loading model {model_name}: {exc}")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    elapsed = time.time() - start_time
    print(f"[WhisperX] Transcription completed for {file.filename} in {elapsed:.2f} seconds")
    return result
