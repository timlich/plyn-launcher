FROM python:3.12-alpine

# ssh runs the launch on the TV; sshpass only when TV_SSH_PASSWORD is used instead of a key.
RUN apk add --no-cache openssh-client sshpass

WORKDIR /app
COPY launcher ./launcher

ENV DATA_DIR=/data \
    LISTEN_PORT=8787 \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8787

CMD ["python", "-m", "launcher"]
