# Linux container image (Debian slim). Build and run it with Podman:
#   podman build -t description-to-ontology-plus-mcp .
#   podman run --rm -p 8000:8000 description-to-ontology-plus-mcp
FROM docker.io/library/python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Run as an unprivileged user, never as root.
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin app

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY knowledge ./knowledge
RUN pip install . && chown -R app:app /app/knowledge

USER app
# Examples, guidelines, the learning dictionary and saved runs live here; mount a volume to keep them.
ENV DESCRIPTION_TO_ONTOLOGY_KNOWLEDGE_DIR=/app/knowledge
VOLUME /app/knowledge

# 8000: REST API (default command). 8765: MCP over streamable HTTP.
EXPOSE 8000 8765
CMD ["description-to-ontology-plus-mcp", "api", "--host", "0.0.0.0", "--port", "8000"]
