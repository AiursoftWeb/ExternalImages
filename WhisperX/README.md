# WhisperX service

## Resident model

Set `WHISPERX_PRELOAD=true` on the WhisperX container to load the configured
`WHISPERX_MODEL` in its inference process before the HTTP application starts.
Startup fails if the model cannot be loaded; the service never reports healthy
with an unloaded model in this mode. Without this opt-in, existing deployments
keep their on-demand loading behavior.

The model remains loaded between requests. Cancelling an active transcription
still terminates its inference process promptly, then restores the configured
model in a background task. Health returns HTTP 503 and transcriptions are not
accepted until a model is resident again. A dead inference process is also
unhealthy, so the container supervisor can restart and preload it.

Preloading exposes the resident weight allocation for capacity planning; it
is not a GPU memory cap or a reservation of peak transcription workspace.
Budget simultaneous ASR, chat, embeddings, and speech peaks before enabling
it on a shared GPU. Startup preloading does not transcribe synthetic audio.

## Low-VRAM tuning and CUDA recovery

The service exposes environment variables to keep transcription peak memory
bounded on shared GPUs and recover cleanly from transient CUDA failures:

- `WHISPERX_COMPUTE_TYPE`: CTranslate2 compute type (e.g. `int8_float16` on
  shared GPUs to cut resident weight VRAM roughly in half, or `float16`).
- `WHISPERX_BEAM_SIZE` (default `1`) and `WHISPERX_BEST_OF` (default `1`):
  reduce concurrent decoding beams and peak activation memory.
- `WHISPERX_VAD_FILTER` (default `true`): filters silent/noise segments via
  bundled offline Silero VAD before Whisper decoding.
- `WHISPERX_CONDITION_ON_PREVIOUS_TEXT` (default `false`): prevents long-audio
  repetition loops across windows.
- `WHISPERX_CPU_FALLBACK` (default `true`), `WHISPERX_CPU_COMPUTE_TYPE`
  (default `int8`), and `WHISPERX_CPU_THREADS` (default `4`): when a GPU
  transcription hits a CUDA error (such as OOM), the poisoned GPU worker
  process is immediately terminated, the request is retried in a disposable
  CPU worker subprocess (keeping `/health` healthy while active), and the
  resident GPU model is restored afterward when `WHISPERX_PRELOAD=true`.
