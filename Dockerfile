FROM python:3.12-slim
# CPU build by default. For an NVIDIA GPU build:  docker compose -f docker-compose.yml -f docker-compose.gpu.yml build
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir torch==2.5.1 torchaudio==2.5.1 --index-url ${TORCH_INDEX} \
 && pip install --no-cache-dir aiohttp==3.10.11 yt-dlp demucs==4.0.1 faster-whisper==1.1.1 soundfile requests
# torch 2.5.1 is pinned so torchaudio.save still works for demucs 4.0.1
COPY app/ /app/
WORKDIR /app
ENV HOME=/tmp TORCH_HOME=/models/torch HF_HOME=/models/hf KARAOKE_ROOT=/karaoke PYTHONDONTWRITEBYTECODE=1
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python3 -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:%s/healthz'%os.environ.get('PORT','8080'),timeout=4)"
CMD ["python3", "-u", "/app/web.py"]
