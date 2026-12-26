FROM python:3.13-slim-trixie AS build
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: --target /deps -r requirements.txt
RUN mkdir /data && chown 65532:65532 /data

FROM gcr.io/distroless/python3-debian13:nonroot
COPY --from=build /deps /deps
COPY --from=build /data /data
WORKDIR /app
COPY warder warder
ENV PYTHONPATH=/deps PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65532:65532
EXPOSE 8080
CMD ["-m", "warder"]
