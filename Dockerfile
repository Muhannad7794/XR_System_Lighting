# Lighting node image. Runs on arm64 (Jetson) and x86-64. No GPU is needed.
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
# Print log lines immediately instead of buffering them
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# gphoto2 controls the capture camera, exiftool reads the exposure settings
# stored in the RAW files.
RUN apt-get update && apt-get install -y --no-install-recommends \
    gphoto2 \
    libimage-exiftool-perl \
    python3 \
    python3-pip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip3 install --no-cache-dir -r requirements.txt

# Build-time check: all libraries load and EXR writing is available.
RUN OPENCV_IO_ENABLE_OPENEXR=1 python3 -c "import cv2, numpy, rawpy; \
assert cv2.imwrite('/tmp/check.exr', numpy.ones((4, 4, 3), numpy.float32)); \
print('numpy', numpy.__version__, '| opencv', cv2.__version__, '| rawpy', rawpy.__version__)" \
    && gphoto2 --version | head -n 1 && rm /tmp/check.exr

# docker-compose.yml mounts these folders over the copies, so that changes to
# code and configuration need no rebuild.
COPY src ./src
COPY diagnostics ./diagnostics
COPY config ./config

CMD ["python3", "src/node.py"]
