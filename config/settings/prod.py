from .base import *  # noqa: F403
from .base import REST_FRAMEWORK, env

DEBUG = False

# Requests reach Django through our Nginx (docker-compose.prod.yml), which overwrites
# X-Forwarded-For with the real client address. Trust exactly that one hop.
REST_FRAMEWORK["NUM_PROXIES"] = env.int("DJANGO_NUM_PROXIES", default=1)

# --- HTTPS hardening ------------------------------------------------------------
# DJANGO_HTTPS=false only for running the production stack locally over plain HTTP
# (http://localhost:8080). A real deployment terminates TLS at Nginx or a load balancer.
HTTPS = env.bool("DJANGO_HTTPS", default=True)

# The proxy terminates TLS and forwards plain HTTP; this header tells Django the original
# request was HTTPS. Only safe because Nginx overwrites the header from clients.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = HTTPS
# Internal probes hit the container directly over HTTP; don't redirect them.
SECURE_REDIRECT_EXEMPT = [r"^health/"]
SESSION_COOKIE_SECURE = HTTPS
CSRF_COOKIE_SECURE = HTTPS
SECURE_HSTS_SECONDS = (
    env.int("DJANGO_SECURE_HSTS_SECONDS", default=60 * 60 * 24 * 30) if HTTPS else 0
)
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = False  # opt-in only once the domain is final; it is hard to undo
SECURE_CONTENT_TYPE_NOSNIFF = True
# The admin's login form posts back to the site; list the public origin(s) here.
CSRF_TRUSTED_ORIGINS = env.list("DJANGO_CSRF_TRUSTED_ORIGINS", default=[])
