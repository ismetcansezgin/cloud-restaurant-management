FROM nginx:1.27-alpine

RUN apk add --no-cache openssl curl \
    && mkdir -p /etc/nginx/certs

COPY 10-generate-self-signed-cert.sh /docker-entrypoint.d/10-generate-self-signed-cert.sh
RUN chmod +x /docker-entrypoint.d/10-generate-self-signed-cert.sh

EXPOSE 80 443
