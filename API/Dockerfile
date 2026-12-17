ARG PYTHON_IMAGE=python:3.13-slim
FROM ${PYTHON_IMAGE} AS shared
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OPENSSL_armcap=0 PAYLOOM_CHAT_DATA=/data
COPY API/requirements-local.txt API/
COPY RAG/retrieval/requirements.txt RAG/retrieval/
RUN pip install --no-cache-dir -r API/requirements-local.txt -r RAG/retrieval/requirements.txt
COPY API/ API/
COPY Application/ Application/
COPY Integrations/ Integrations/
COPY RAG/ RAG/
COPY syntheticDataGenerator/ syntheticDataGenerator/
FROM shared AS graph
COPY Agents/ Agents/
RUN pip install --no-cache-dir -r Agents/requirements.txt
USER 10001:10001
CMD ["python", "-m", "uvicorn", "API.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]

FROM shared AS chat
USER 10001:10001
CMD ["python", "-m", "uvicorn", "API.local_chat:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
