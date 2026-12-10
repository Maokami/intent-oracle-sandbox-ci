FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN apt-get update && apt-get install -y --no-install-recommends clang z3 python3-pytest && rm -rf /var/lib/apt/lists/*
COPY probe_sandbox.py /opt/probe.py
USER 65534:65534
WORKDIR /work
ENTRYPOINT ["/usr/bin/prlimit","--as=4294967296:4294967296","--","/usr/bin/env","-i","PATH=/usr/local/bin:/usr/bin:/bin","LANG=C","HOME=/home/job","python3","-I","-B","/opt/probe.py"]
