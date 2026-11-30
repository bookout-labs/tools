FROM python:3.12-slim
RUN pip install --no-cache-dir uv==0.12.18
WORKDIR /opt/foreman
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-dev
ENV PATH="/opt/foreman/.venv/bin:${PATH}"
