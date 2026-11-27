FROM python:3.12-slim AS lock-export

RUN pip install --no-cache-dir poetry==2.2.1 poetry-plugin-export==1.9.0
WORKDIR /build
COPY pyproject.toml poetry.lock ./
RUN poetry export --only main --extras ssl --format requirements.txt --output /requirements.txt

FROM python:3.15.2-slim AS build

RUN python -m venv /opt/streamrip
ENV PATH="/opt/streamrip/bin:$PATH"
COPY --from=lock-export /requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY streamrip/ ./streamrip/
RUN pip install --no-cache-dir --no-deps . && pip check

FROM python:3.15.2-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg flac \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/streamrip /opt/streamrip
ENV PATH="/opt/streamrip/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XDG_CONFIG_HOME=/tmp
ENTRYPOINT ["/opt/streamrip/bin/rip"]
