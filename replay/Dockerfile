FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
# Trusted toolchain only.  No project code is ever copied into this image.
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential g++ clang cmake ninja-build make pkg-config file \
      catch2 zlib1g-dev liblzma-dev liblz4-dev less \
    && rm -rf /var/lib/apt/lists/*
# System interpreter tools used by the pybind11 test suite, plus uv for
# date-bounded wheel resolution on the (networked, source-free) fetch step.
RUN python3 -m pip install --no-cache-dir pytest==7.4.4 pytest-timeout==2.3.1 numpy==1.26.4 uv==0.5.11
# CPython 3.11 for PRs developed before 2024 (3.12 deprecations break their pinned test stacks)
RUN UV_PYTHON_INSTALL_DIR=/opt/python uv python install 3.11.11 \
    && ln -s "$(ls -d /opt/python/cpython-3.11.11-*/bin)/python3.11" /usr/local/bin/python3.11 \
    && rm -f /opt/python/cpython-3.11.11-*/lib/python3.11/EXTERNALLY-MANAGED \
    && /usr/local/bin/python3.11 -m ensurepip \
    && /usr/local/bin/python3.11 -m pip --version \
    && chmod -R a+rX /opt/python \
    && /usr/local/bin/python3.11 -c 'import sys; assert sys.version_info[:2] == (3, 11)'
COPY replay/sandbox_runner.py /opt/replay/sandbox_runner.py
COPY replay/candidate_runner.py /opt/replay/candidate_runner.py
COPY replay/fetch_wheels.py /opt/replay/fetch_wheels.py
USER 65534:65534
WORKDIR /work
ENTRYPOINT ["/usr/bin/prlimit","--as=4294967296:4294967296","--","/usr/bin/env","-i","PATH=/usr/local/bin:/usr/bin:/bin","LANG=C.UTF-8","HOME=/home/job","python3","-I","-B","/opt/replay/sandbox_runner.py"]
