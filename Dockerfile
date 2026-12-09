# syntax=docker/dockerfile:1
FROM python:3.11-slim

# Everything runs in a single process: the API server dlopen()s the plugin
# builds into itself, so there is no separate plugin host to deploy.
WORKDIR /app

COPY qc_diag/ /app/qc_diag/
COPY qcdiag.py /app/qcdiag.py
COPY samples/ /app/samples/
COPY scripts/build_samples.sh /app/scripts/build_samples.sh

ENV QC_HOST=0.0.0.0 \
    QC_PORT=8099 \
    QC_SAMPLES_DIR=/app/samples \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Sample ELF builds are committed to the image; rebuild them in-place when a
# compiler is present so the image is reproducible from source.
RUN chmod +x /app/scripts/build_samples.sh \
    && (/app/scripts/build_samples.sh /app/samples || true) \
    && python3 -I -c "import sys; sys.path.insert(0, '/app'); from qc_diag import elf; \
assert elf.parse_build_id(open('/app/samples/libqc_grader-v1.so','rb').read()); \
assert elf.parse_build_id(open('/app/samples/libqc_grader-v2.so','rb').read()); \
assert elf.parse_build_id(open('/app/samples/libqc_grader-nocb.so','rb').read())"

EXPOSE 8099

# Probe /health with the interpreter we already ship (no curl dependency).
HEALTHCHECK --interval=10s --timeout=2s --start-period=3s --retries=3 \
    CMD python3 -c "import json,urllib.request,sys; \
sys.exit(0 if json.load(urllib.request.urlopen('http://127.0.0.1:8099/health', timeout=2))['ok'] else 1)"

ENTRYPOINT ["python3", "-I", "/app/qcdiag.py"]
CMD ["--host", "0.0.0.0", "--port", "8099", "--samples-dir", "/app/samples"]
