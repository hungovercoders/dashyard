# An ordinary Streamlit image. Nothing in it knows about dashyard: it listens on Streamlit's
# usual port and serves at /. The base image is an argument so it can come from a mirror.
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}
RUN pip install --no-cache-dir "streamlit>=1.40,<2" "boto3>=1.35,<2" "pyjwt[crypto]>=2.9,<3"
COPY app.py seed.py /app/
# Streamlit keeps its state under $HOME, which must be writable by the user below.
ENV HOME=/tmp
USER 1000
EXPOSE 8501
# enableCORS / enableXsrfProtection off: Streamlit is behind a proxy that does those checks.
ENTRYPOINT ["streamlit", "run", "/app/app.py", "--server.port", "8501", "--server.address", "0.0.0.0", "--server.headless", "true", "--server.enableCORS", "false", "--server.enableXsrfProtection", "false", "--server.fileWatcherType", "none", "--client.toolbarMode", "minimal", "--browser.gatherUsageStats", "false"]
