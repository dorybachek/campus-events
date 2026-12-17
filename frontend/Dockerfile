# Frontend состоит из статических HTML, CSS и JS. Nginx отдаёт файлы
# без отдельной сборки JavaScript. В Compose образ использует
# nginx.conf, а Kubernetes монтирует конфигурацию для своего этапа.
FROM nginx:alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY index.html app.js styles.css /usr/share/nginx/html/
