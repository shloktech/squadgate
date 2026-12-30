# "app" is squadgate as it runs. "test" is the same packages and the same files, plus the tests.
# The first build needs the network. After that everything but the last steps comes from Docker's cache.

FROM python:3.12-slim AS packages
RUN useradd --uid 10001 --create-home app && install -d -o app -g app /data /inbox
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
COPY requirements.txt .
# pipeline.py hands over this computer's own pip settings, such as the address of a company registry. They do not stay in the image.
RUN --mount=type=secret,id=pip,target=/etc/pip.conf pip install -r requirements.txt
# DuckDB fetches its TPC-H generator from the internet. It is put in here, so that the application and its tests need no internet.
COPY deploy/tpch.py deploy/
USER app
RUN python deploy/tpch.py
USER root

FROM packages AS app
COPY deploy/healthy.py deploy/
COPY warehouse warehouse
COPY squadgate squadgate
RUN python -m compileall -q squadgate
USER app
ENV SQUADGATE_VAR=/data
EXPOSE 8000
CMD ["python", "-m", "squadgate", "--store", "/data/ui", "serve", "--host", "0.0.0.0", "--no-browser"]
ARG VERSION=dev
ENV SQUADGATE_VERSION=$VERSION

FROM packages AS test
COPY requirements-dev.txt .
RUN --mount=type=secret,id=pip,target=/etc/pip.conf pip install -r requirements-dev.txt
COPY --from=app /app /app
COPY pyproject.toml run.py ./
COPY tests tests
USER app
ENV SQUADGATE_VAR=/tmp/var PYTEST_ADDOPTS="-p no:cacheprovider"
CMD ["python", "-m", "pytest", "tests"]
