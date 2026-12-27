FROM python:3.13-slim
WORKDIR /srv
RUN pip install --no-cache-dir uv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache
COPY app ./app
RUN useradd -m runner
USER runner
ENV PATH=/srv/.venv/bin:$PATH
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
