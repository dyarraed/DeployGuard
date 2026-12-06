FROM docker.io/library/nginx:1.30.8-alpine@sha256:0616b208d25086f7a903e993626c56193787307fec4423bf7d3ce77194d2b1c5

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY index.html styles.css api.js app.js /usr/share/nginx/html/

EXPOSE 8080
