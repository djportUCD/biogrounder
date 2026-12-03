FROM docker.io/library/python:3.15-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY knowledge ./knowledge
RUN pip install --no-cache-dir .
ENV DESCRIPTION_TO_ONTOLOGY_KNOWLEDGE_DIR=/app/knowledge
EXPOSE 8000 8765
CMD ["description-to-ontology-plus-mcp", "api", "--host", "0.0.0.0", "--port", "8000"]
