# Hugging Face Spaces (Docker SDK) — also runs anywhere: docker build -t herondesk . && docker run -p 7860:7860 herondesk
FROM python:3.11-slim

RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH \
    PYTHONUNBUFFERED=1 DATA_DIR=/home/user/data
WORKDIR /home/user/app

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir --user -r requirements.txt

COPY --chown=user . .
# Pre-download the embedding model and build the KB index at build time so cold starts are fast
RUN python -c "from app import db, seed, rag; db.init(); seed.seed_if_empty(); rag.build_index()"

EXPOSE 7860
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860", "--proxy-headers", "--forwarded-allow-ips", "*"]
