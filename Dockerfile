FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    ASPHALT_DB_PATH=/app/data/asphalt_mixer_feats.sqlite3 \
    ASPHALT_CONTRACT_PATH=/app/configs/asphalt_feature_contract.json \
    ASPHALT_SEED_PATH=/app/configs/mixer_baseline_seed.json \
    ASPHALT_AUDIT_EXPORT_PATH=/app/data/audit_chain_export.json

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

CMD ["python3", "-m", "asphalt_mixer_feats.server", "--host", "0.0.0.0", "--port", "8000"]
