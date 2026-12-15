ARG PYTHON_IMAGE=python:3.13-slim
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY RAG/retrieval/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
# The component test image also runs in ARM VMs with misreported CPU extensions.
# Use OpenSSL's portable path; certificates and cipher policy are unchanged.
ENV OPENSSL_armcap=0
COPY RAG/retrieval /app/RAG/retrieval
COPY syntheticDataGenerator/payloom /app/syntheticDataGenerator/payloom
COPY syntheticDataGenerator/data/service_map.json /app/syntheticDataGenerator/data/service_map.json
USER 10001:10001
CMD ["python", "-m", "unittest", "RAG.retrieval.test_retrieval"]
