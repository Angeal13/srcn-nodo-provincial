import multiprocessing, os

# Provincial node — serves all installations in the province
# Bind to all interfaces: intranet (for installations) + any WAN (for inter-provincial)
bind = f"0.0.0.0:{os.environ.get('LAN_PORT', '5000')}"
backlog = 512
workers = int(os.environ.get('GUNICORN_WORKERS', min(multiprocessing.cpu_count() * 2 + 1, 9)))
worker_class = "sync"
threads = 4          # More threads: handles many installations concurrently
timeout = 120
keepalive = 10
graceful_timeout = 30
accesslog = "/var/log/bioko_health/gunicorn_access.log"
errorlog  = "/var/log/bioko_health/gunicorn_error.log"
loglevel  = "warning"
pidfile   = "/run/bioko_health/gunicorn.pid"
user = "bioko"
group = "bioko"
daemon = False
