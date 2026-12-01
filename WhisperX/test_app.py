import importlib
import asyncio
import queue
import time
from unittest.mock import Mock, patch
import io
import os
import sys
import threading
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


class FakeFastAPI:
    def __init__(self, **kwargs):
        self.lifespan = kwargs.get("lifespan")

    def middleware(self, _):
        return self.route

    def get(self, _):
        return self.route

    def post(self, _):
        return self.route

    @staticmethod
    def route(function):
        return function


class FakeHTTPException(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class FakeJSONResponse:
    def __init__(self, status_code=200, content=None):
        self.status_code = status_code
        self.content = content


def parameter(default=None, **_):
    return default


class FakeWhisperModel:
    def __init__(self, *args, **kwargs):
        self.init_args = args
        self.init_kwargs = kwargs

    def transcribe(self, audio_path, language=None, **kwargs):
        fake_segment = types.SimpleNamespace(start=0.0, end=1.5, text="Hello world")
        fake_info = types.SimpleNamespace(language="en")
        return [fake_segment], fake_info


def load_app_module():
    module_names = ["faster_whisper", "fastapi", "fastapi.responses", "models_config"]
    original_modules = {name: sys.modules.get(name) for name in module_names}
    original_token = os.environ.get("ASR_WHISPERX_TOKEN")
    faster_whisper = types.ModuleType("faster_whisper")
    faster_whisper.WhisperModel = FakeWhisperModel
    fastapi = types.ModuleType("fastapi")
    fastapi.BackgroundTasks = object
    fastapi.FastAPI = FakeFastAPI
    fastapi.File = parameter
    fastapi.Form = parameter
    fastapi.Header = parameter
    fastapi.HTTPException = FakeHTTPException
    fastapi.Request = object
    fastapi.UploadFile = object
    responses = types.ModuleType("fastapi.responses")
    responses.JSONResponse = FakeJSONResponse
    models_config = types.ModuleType("models_config")
    models_config.BAKED_MODELS = ["large-v3"]
    models_config.ensure_baked_model = lambda _: None

    try:
        sys.modules["faster_whisper"] = faster_whisper
        sys.modules["fastapi"] = fastapi
        sys.modules["fastapi.responses"] = responses
        sys.modules["models_config"] = models_config
        os.environ["ASR_WHISPERX_TOKEN"] = "test-token"
        sys.modules.pop("app", None)
        return importlib.import_module("app")
    finally:
        for name, module in original_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        if original_token is None:
            os.environ.pop("ASR_WHISPERX_TOKEN", None)
        else:
            os.environ["ASR_WHISPERX_TOKEN"] = original_token


class InferenceProcessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = load_app_module()

    def test_startup_preloads_before_serving_and_stops_on_shutdown(self):
        process = Mock()
        events = []
        process.preload.side_effect = lambda: events.append("loaded")
        process.stop.side_effect = lambda: events.append("stopped")

        async def run():
            async with self.app.lifespan(None):
                self.assertEqual(events, ["loaded"])
                events.append("serving")

        with patch.object(self.app, "PRELOAD_ENABLED", True), patch.object(self.app, "inference_process", process):
            asyncio.run(run())
        self.assertEqual(events, ["loaded", "serving", "stopped"])

    def test_failed_preload_prevents_startup_and_cleans_worker(self):
        process = Mock()
        process.preload.side_effect = RuntimeError("CUDA out of memory")

        async def run():
            async with self.app.lifespan(None):
                self.fail("Failed preload must not begin serving")

        with patch.object(self.app, "PRELOAD_ENABLED", True), patch.object(self.app, "inference_process", process):
            with self.assertRaisesRegex(RuntimeError, "out of memory"):
                asyncio.run(run())
        process.stop.assert_called_once()

    def test_preload_worker_loads_without_an_audio_request(self):
        commands, results = queue.Queue(), queue.Queue()
        commands.put({"task_id": "startup", "operation": "preload", "model": "large-v3"})
        commands.put(None)
        model = Mock()
        with patch.object(self.app, "load_model", return_value=model) as load:
            self.app.inference_worker(commands, results)
        load.assert_called_once_with("large-v3")
        model.transcribe.assert_not_called()
        self.assertEqual(results.get()["status"], "model_loaded")
        self.assertEqual(results.get()["status"], "completed")

    def test_worker_applies_low_vram_transcribe_options_and_cpu_override(self):
        commands, results = queue.Queue(), queue.Queue()
        commands.put({
            "task_id": "cpu-job",
            "audio_path": "/tmp/meeting.m4a",
            "model": "large-v3",
            "language": "zh",
            "response_format": "json",
            "device": "cpu",
            "compute_type": "int8",
            "cpu_threads": 4,
        })
        commands.put(None)
        model = Mock()
        model.transcribe.return_value = (
            [types.SimpleNamespace(start=0.0, end=2.0, text="你好")],
            types.SimpleNamespace(language="zh"),
        )
        with patch.object(self.app, "load_model", return_value=model) as load:
            self.app.inference_worker(commands, results)

        load.assert_called_once_with("large-v3", device="cpu", compute_type="int8", cpu_threads=4)
        model.transcribe.assert_called_once_with(
            "/tmp/meeting.m4a",
            language="zh",
            beam_size=1,
            best_of=1,
            vad_filter=True,
            condition_on_previous_text=False,
        )
        self.assertEqual(results.get()["status"], "model_loaded")
        completed = results.get()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["payload"], {"text": "你好"})

    def test_is_cuda_error_distinguishes_cuda_from_media_errors(self):
        self.assertTrue(self.app.is_cuda_error("CUDA failed with error out of memory"))
        self.assertTrue(self.app.is_cuda_error("parallel_for failed: cudaErrorInvalidDevice: invalid device ordinal"))
        self.assertTrue(self.app.is_cuda_error("CUBLAS_STATUS_ALLOC_FAILED"))
        self.assertFalse(self.app.is_cuda_error("Invalid data found when processing input"))

    def test_cuda_oom_recycles_gpu_worker_falls_back_to_cpu_and_restores_gpu(self):
        process = self.app.InferenceProcess()
        gpu_proc = FakeProcess()
        cpu_proc = FakeProcess()
        restored_gpu_proc = FakeProcess()
        spawned = [cpu_proc, restored_gpu_proc]
        sent_commands = []
        health_during_fallback = []

        def fake_start():
            next_proc = spawned.pop(0)
            cmd_q = RecordingQueue(sent_commands)
            res_q = ClosableQueue()
            process.process = next_proc
            process.command_queue = cmd_q
            process.result_queue = res_q
            process.generation += 1
            process.loaded_model = None

            if next_proc is cpu_proc:
                def fulfill_cpu():
                    while not sent_commands or sent_commands[-1].get("device") != "cpu":
                        time.sleep(0.01)
                    health_during_fallback.append(process.loaded_models())
                    res_q.put({"task_id": "job-1", "status": "model_loaded", "model": "large-v3"})
                    res_q.put({"task_id": "job-1", "status": "completed", "model": "large-v3", "payload": {"text": "cpu ok"}})

                threading.Thread(target=fulfill_cpu, daemon=True).start()
            else:
                def fulfill_restore():
                    while not sent_commands or sent_commands[-1].get("operation") != "preload":
                        time.sleep(0.01)
                    restore_id = sent_commands[-1]["task_id"]
                    res_q.put({"task_id": restore_id, "status": "model_loaded", "model": "large-v3"})
                    res_q.put({"task_id": restore_id, "status": "completed", "model": "large-v3", "payload": None})

                threading.Thread(target=fulfill_restore, daemon=True).start()

        gpu_cmd_q = RecordingQueue(sent_commands)
        gpu_res_q = ClosableQueue()
        gpu_res_q.put({
            "task_id": "job-1",
            "status": "failed",
            "error": "CUDA failed with error out of memory",
        })
        process.process = gpu_proc
        process.command_queue = gpu_cmd_q
        process.result_queue = gpu_res_q
        process.loaded_model = "large-v3"

        with patch.object(self.app, "PRELOAD_ENABLED", True), \
                patch.object(process, "_start_process", side_effect=fake_start), \
                patch.dict(os.environ, {"WHISPERX_DEVICE": "cuda", "WHISPERX_CPU_FALLBACK": "true"}):
            result = process.transcribe("job-1", "/tmp/audio.m4a", "large-v3", "zh", "json")

        self.assertEqual(result, {"text": "cpu ok"})
        self.assertTrue(gpu_proc.terminated.is_set())
        self.assertTrue(cpu_proc.terminated.is_set())
        self.assertEqual(health_during_fallback, [["large-v3"]])
        self.assertIs(process.process, restored_gpu_proc)
        self.assertEqual(process.loaded_models(), ["large-v3"])
        self.assertEqual(sent_commands[1]["device"], "cpu")
        self.assertEqual(sent_commands[1]["compute_type"], "int8")
        self.assertEqual(sent_commands[1]["cpu_threads"], 4)

    def test_cpu_fallback_returns_result_even_if_gpu_restore_fails(self):
        process = self.app.InferenceProcess()
        gpu_proc = FakeProcess()
        cpu_proc = FakeProcess()
        broken_restore_proc = FakeProcess()
        spawned = [cpu_proc, broken_restore_proc]
        sent_commands = []

        def fake_start():
            next_proc = spawned.pop(0)
            cmd_q = RecordingQueue(sent_commands)
            res_q = ClosableQueue()
            process.process = next_proc
            process.command_queue = cmd_q
            process.result_queue = res_q
            process.generation += 1
            process.loaded_model = None
            if next_proc is cpu_proc:
                res_q.put({"task_id": "job-2", "status": "completed", "model": "large-v3", "payload": {"text": "saved"}})
            else:
                def fail_restore():
                    while not sent_commands or sent_commands[-1].get("operation") != "preload":
                        time.sleep(0.01)
                    res_q.put({
                        "task_id": sent_commands[-1]["task_id"],
                        "status": "failed",
                        "error": "CUDA failed with error out of memory",
                    })
                threading.Thread(target=fail_restore, daemon=True).start()

        gpu_res_q = ClosableQueue()
        gpu_res_q.put({"task_id": "job-2", "status": "failed", "error": "CUDA failed with error out of memory"})
        process.process = gpu_proc
        process.command_queue = RecordingQueue(sent_commands)
        process.result_queue = gpu_res_q
        process.loaded_model = "large-v3"

        with patch.object(self.app, "PRELOAD_ENABLED", True), \
                patch.object(process, "_start_process", side_effect=fake_start), \
                patch.dict(os.environ, {"WHISPERX_DEVICE": "cuda", "WHISPERX_CPU_FALLBACK": "true"}):
            result = process.transcribe("job-2", "/tmp/audio.m4a", "large-v3", "", "json")

        self.assertEqual(result, {"text": "saved"})
        self.assertEqual(process.loaded_models(), [])

    def test_cpu_fallback_failure_recycles_cpu_worker_and_schedules_gpu_restore(self):
        process = self.app.InferenceProcess()
        gpu_proc = FakeProcess()
        cpu_proc = FakeProcess()
        sent_commands = []

        def fake_start():
            cmd_q = RecordingQueue(sent_commands)
            res_q = ClosableQueue()
            res_q.put({"task_id": "job-5", "status": "failed", "error": "CPU fallback failed"})
            process.process = cpu_proc
            process.command_queue = cmd_q
            process.result_queue = res_q
            process.generation += 1
            process.loaded_model = None

        gpu_res_q = ClosableQueue()
        gpu_res_q.put({"task_id": "job-5", "status": "failed", "error": "CUDA failed with error out of memory"})
        process.process = gpu_proc
        process.command_queue = RecordingQueue(sent_commands)
        process.result_queue = gpu_res_q
        process.loaded_model = "large-v3"

        with patch.object(self.app, "PRELOAD_ENABLED", True), \
                patch.object(process, "_start_process", side_effect=fake_start), \
                patch.object(process, "schedule_preload_restore") as schedule_restore, \
                patch.dict(os.environ, {"WHISPERX_DEVICE": "cuda", "WHISPERX_CPU_FALLBACK": "true"}):
            with self.assertRaisesRegex(RuntimeError, "CPU fallback failed"):
                process.transcribe("job-5", "/tmp/audio.m4a", "large-v3", "", "json")

        self.assertTrue(gpu_proc.terminated.is_set())
        self.assertTrue(cpu_proc.terminated.is_set())
        schedule_restore.assert_called_once()

    def test_cancel_during_cpu_fallback_terminates_cpu_worker_cleanly(self):
        process = self.app.InferenceProcess()
        gpu_proc = FakeProcess()
        cpu_proc = FakeProcess()
        cpu_started = threading.Event()
        sent_commands = []

        def fake_start():
            process.process = cpu_proc
            process.command_queue = RecordingQueue(sent_commands)
            process.result_queue = ClosableQueue()
            process.generation += 1
            process.loaded_model = None
            cpu_started.set()

        gpu_res_q = ClosableQueue()
        gpu_res_q.put({"task_id": "job-cancel", "status": "failed", "error": "CUDA failed with error out of memory"})
        process.process = gpu_proc
        process.command_queue = RecordingQueue(sent_commands)
        process.result_queue = gpu_res_q
        process.loaded_model = "large-v3"

        outcome = []

        def run_transcribe():
            try:
                with patch.object(self.app, "PRELOAD_ENABLED", True), \
                        patch.object(process, "_start_process", side_effect=fake_start), \
                        patch.dict(os.environ, {"WHISPERX_DEVICE": "cuda", "WHISPERX_CPU_FALLBACK": "true"}):
                    process.transcribe("job-cancel", "/tmp/audio.m4a", "large-v3", "", "json")
            except self.app.TranscriptionCancelled:
                outcome.append("cancelled")

        worker_thread = threading.Thread(target=run_transcribe)
        worker_thread.start()
        self.assertTrue(cpu_started.wait(timeout=2))
        cancel_status = process.cancel("job-cancel")
        worker_thread.join(timeout=2)

        self.assertEqual(cancel_status, "cancelled")
        self.assertEqual(outcome, ["cancelled"])
        self.assertTrue(cpu_proc.terminated.is_set())

    def test_cuda_error_without_cpu_fallback_recycles_worker_and_schedules_restore(self):
        process = self.app.InferenceProcess()
        gpu_proc = FakeProcess()
        gpu_res_q = ClosableQueue()
        gpu_res_q.put({
            "task_id": "job-3",
            "status": "failed",
            "error": "parallel_for failed: cudaErrorInvalidDevice: invalid device ordinal",
        })
        process.process = gpu_proc
        process.command_queue = RecordingQueue([])
        process.result_queue = gpu_res_q
        process.loaded_model = "large-v3"

        with patch.object(self.app, "PRELOAD_ENABLED", True), \
                patch.object(process, "schedule_preload_restore") as schedule_restore, \
                patch.dict(os.environ, {"WHISPERX_DEVICE": "cuda", "WHISPERX_CPU_FALLBACK": "false"}):
            with self.assertRaisesRegex(RuntimeError, "cudaErrorInvalidDevice"):
                process.transcribe("job-3", "/tmp/audio.m4a", "large-v3", "", "json")

        self.assertTrue(gpu_proc.terminated.is_set())
        self.assertIsNone(process.process)
        schedule_restore.assert_called_once()

    def test_non_cuda_error_keeps_healthy_gpu_worker_without_cpu_fallback(self):
        process = self.app.InferenceProcess()
        gpu_proc = FakeProcess()
        gpu_res_q = ClosableQueue()
        gpu_res_q.put({
            "task_id": "job-4",
            "status": "failed",
            "error": "Invalid data found when processing input",
        })
        process.process = gpu_proc
        process.command_queue = RecordingQueue([])
        process.result_queue = gpu_res_q
        process.loaded_model = "large-v3"

        with patch.object(self.app, "PRELOAD_ENABLED", True), \
                patch.object(process, "_run_cpu_fallback") as fallback, \
                patch.dict(os.environ, {"WHISPERX_DEVICE": "cuda", "WHISPERX_CPU_FALLBACK": "true"}):
            with self.assertRaisesRegex(RuntimeError, "Invalid data"):
                process.transcribe("job-4", "/tmp/bad.m4a", "large-v3", "", "json")

        self.assertFalse(gpu_proc.terminated.is_set())
        self.assertIs(process.process, gpu_proc)
        fallback.assert_not_called()

    def test_health_fails_while_resident_model_is_unavailable(self):
        process = Mock()
        process.loaded_models.return_value = []
        with patch.object(self.app, "PRELOAD_ENABLED", True), patch.object(self.app, "inference_process", process):
            self.assertEqual(self.app.health().status_code, 503)
            process.loaded_models.return_value = ["large-v3"]
            self.assertEqual(self.app.health()["models_loaded"], ["large-v3"])

    def test_missing_resident_model_rejects_transcription_without_lazy_load(self):
        process = self.app.InferenceProcess()
        with patch.object(self.app, "PRELOAD_ENABLED", True), patch.object(process, "_start_process") as start:
            with self.assertRaises(self.app.TranscriptionUnavailable):
                process.transcribe("next", "/tmp/audio.wav", "large-v3", "", "json")
        start.assert_not_called()
        self.assertTrue(process.run_lock.acquire(blocking=False))
        process.run_lock.release()

    def test_cancel_schedules_resident_model_restoration(self):
        process, tasks = Mock(), Mock()
        process.cancel.return_value = "cancelled"
        with patch.object(self.app, "PRELOAD_ENABLED", True), patch.object(self.app, "inference_process", process):
            response = self.app.cancel(tasks, "active")
        self.assertEqual(response.status_code, 200)
        tasks.add_task.assert_called_once_with(process.preload)

    def test_cancel_unknown_task_does_not_reload_model(self):
        process, tasks = Mock(), Mock()
        process.cancel.return_value = "accepted"
        with patch.object(self.app, "PRELOAD_ENABLED", True), patch.object(self.app, "inference_process", process):
            response = self.app.cancel(tasks, "unknown")
        self.assertEqual(response.status_code, 202)
        tasks.add_task.assert_not_called()

    def test_busy_process_rejects_another_transcription(self):
        process = self.app.InferenceProcess()
        process.run_lock.acquire()
        self.addCleanup(process.run_lock.release)

        with self.assertRaises(self.app.TranscriptionBusy):
            process.transcribe("second", "/tmp/audio.wav", "large-v3", "", "json")

    def test_busy_endpoint_returns_conflict(self):
        self.app.inference_process.run_lock.acquire()
        self.addCleanup(self.app.inference_process.run_lock.release)
        upload = types.SimpleNamespace(filename="audio.wav", file=io.BytesIO(b"audio"))

        with self.assertRaises(self.app.HTTPException) as raised:
            self.app.transcribe(upload, "large-v3", "", "json", "second")

        self.assertEqual(raised.exception.status_code, 409)

    def test_cancel_waits_for_active_task_cleanup(self):
        process = self.app.InferenceProcess()
        task_done = threading.Event()
        fake_process = FakeProcess()
        process.process = fake_process
        process.command_queue = object()
        process.result_queue = object()
        process.active_task_id = "active"
        process.active_task_done = task_done

        result = []
        cancel_thread = threading.Thread(target=lambda: result.append(process.cancel("active")))
        cancel_thread.start()
        self.assertTrue(fake_process.terminated.wait(timeout=1))
        self.assertTrue(cancel_thread.is_alive())

        task_done.set()
        cancel_thread.join(timeout=1)
        self.assertFalse(cancel_thread.is_alive())
        self.assertEqual(result, ["cancelled"])


class ClosableQueue(queue.Queue):
    def close(self):
        return None

    def join_thread(self):
        return None


class RecordingQueue:
    def __init__(self, sink):
        self.sink = sink

    def put(self, item):
        self.sink.append(item)

    def close(self):
        return None

    def join_thread(self):
        return None


class FakeProcess:
    def __init__(self):
        self.alive = True
        self.terminated = threading.Event()

    def is_alive(self):
        return self.alive

    def terminate(self):
        self.alive = False
        self.terminated.set()

    def join(self, timeout=None):
        return None

    def kill(self):
        self.alive = False


if __name__ == "__main__":
    unittest.main()
