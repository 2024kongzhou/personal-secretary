FROM python:3.12-slim

# 依赖：cryptography(Passkey加密) + cbor2(WebAuthn CBOR)
RUN pip install --no-cache-dir cryptography cbor2

# 工作目录
WORKDIR /app

# 环境变量(运行时可被 docker run 覆盖)
ENV PORT=8080 \
    SECRETARY_ROOT=/data \
    SECRETARY_WEB=/web \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1

EXPOSE 8080

# 小雅后端入口
CMD ["python3", "/app/server.py"]
