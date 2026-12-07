# AquaGuard on a Hugging Face Docker Space (always-on public demo).
# Copied to the Space root by .github/workflows/deploy-hf.yml; the Space README sets app_port: 8501.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 curl && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH PYTHONUTF8=1 PYTHONUNBUFFERED=1
WORKDIR /home/user/app
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir --user -r requirements.txt
COPY --chown=user . .
# public BattLeDIM data + forecast models are built into the image (same steps as the clean-install workflow)
RUN python scripts/download_data.py && python scripts/prepare_data.py && python scripts/train_forecast.py
EXPOSE 8501
CMD ["bash", "deploy/hf/start.sh"]
