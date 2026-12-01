FROM hub.aiursoft.com/aiursoft/internalimages/nvidia:latest

ARG SINGLE_MODEL=true
ARG USE_PYPI_MIRROR=false
ENV SINGLE_MODEL=${SINGLE_MODEL}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    WHISPERX_MODEL=large-v3 \
    WHISPERX_DEVICE=cuda \
    WHISPERX_COMPUTE_TYPE=float16 \
    WHISPERX_BEAM_SIZE=1 \
    WHISPERX_BEST_OF=1 \
    WHISPERX_VAD_FILTER=true \
    WHISPERX_CONDITION_ON_PREVIOUS_TEXT=false \
    WHISPERX_CPU_FALLBACK=true \
    WHISPERX_CPU_COMPUTE_TYPE=int8 \
    WHISPERX_CPU_THREADS=4 \
    CUDA_VISIBLE_DEVICES=0 \
    HF_HOME=/root/.cache/huggingface \
    LD_LIBRARY_PATH=/usr/local/lib/python3.12/dist-packages/nvidia/cublas/lib:/usr/local/lib/python3.12/dist-packages/nvidia/cudnn/lib:$LD_LIBRARY_PATH

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN install_dependencies() { \
        pip install --index-url "$1" \
            --timeout 120 \
            --retries 5 \
            "fastapi==0.116.1" \
            "uvicorn[standard]==0.35.0" \
            "python-multipart==0.0.20" \
            "av==13.1.0" \
            "faster-whisper==1.2.1" \
            "ctranslate2==4.7.2" \
            "nvidia-cublas-cu12==12.8.4.1" \
            "nvidia-cudnn-cu12==9.10.2.21"; \
    }; \
    if [ "$USE_PYPI_MIRROR" = "true" ]; then \
        install_dependencies https://pypi.tuna.tsinghua.edu.cn/simple \
        || { echo "Tsinghua PyPI installation failed; retrying with Aliyun PyPI." >&2; \
             install_dependencies https://mirrors.aliyun.com/pypi/simple/; } \
        || { echo "Aliyun PyPI installation failed; retrying with Tencent PyPI." >&2; \
             install_dependencies https://mirrors.cloud.tencent.com/pypi/simple/; } \
        || { echo "Tencent PyPI installation failed; retrying with official PyPI." >&2; \
             install_dependencies https://pypi.org/simple; }; \
    else \
        install_dependencies https://pypi.org/simple; \
    fi

# Bake the curated model levels (models_config.BAKED_MODELS) into the image
# at build time so ops can switch offline. The cached weights are device-agnostic
# and app.py reloads them onto the GPU (WHISPERX_DEVICE=cuda) at runtime.
COPY models_config.py bake_models.py /app/
RUN HF_HUB_DISABLE_XET=1 python bake_models.py

ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1

COPY app.py /app/app.py

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5m --retries=3 \
    CMD python -c "import os, urllib.request; request = urllib.request.Request('http://127.0.0.1:8000/health', headers={'Authorization': 'Bearer ' + os.environ['ASR_WHISPERX_TOKEN']}); urllib.request.urlopen(request, timeout=3).read()" || exit 1

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
