"""Configuration Django — Faso ISP Manager."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=False)


def _env_bool(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-change-in-production")
DEBUG = _env_bool("DJANGO_DEBUG", "1")
ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get(
        "DJANGO_ALLOWED_HOSTS",
        "localhost,127.0.0.1,web,testserver",
    ).split(",")
    if h.strip()
]

_csrf_raw = os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "")
# On ne garde que les origines valides (contenant un schéma "://"), pour qu'une
# faute de frappe dans la variable d'environnement ne fasse jamais planter le
# démarrage de Django (erreur 4_0.E001).
CSRF_TRUSTED_ORIGINS = [x.strip() for x in _csrf_raw.split(",") if "://" in x.strip()]

# Origines de confiance construites automatiquement à partir des hôtes autorisés
# (en https ET http) : les formulaires passent en https sans réglage manuel
# fragile. Ainsi une adresse mal écrite dans la variable d'env ne casse plus rien.
for _host in ALLOWED_HOSTS:
    _host = _host.strip()
    if not _host or _host == "*" or _host.startswith("."):
        continue
    for _scheme in ("https", "http"):
        _origin = f"{_scheme}://{_host}"
        if _origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(_origin)

# Derrière le reverse-proxy (Coolify/Traefik), les requêtes arrivent en https :
# on fait toujours confiance à l'en-tête X-Forwarded-Proto pour que Django sache
# qu'il est en https (nécessaire à la vérification CSRF des formulaires).
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

_behind_tls = _env_bool("DJANGO_BEHIND_TLS_PROXY", "0")
if _behind_tls:
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_CONTENT_TYPE_NOSNIFF = True

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "axes",
    "apps.tenants",
    "apps.accounts",
    "apps.core",
    "apps.wifi_zone",
    "apps.finance",
    "apps.monitoring",
    "apps.notifications",
    "apps.simulation",
    "django_q",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "axes.middleware.AxesMiddleware",
    "apps.tenants.middleware.TenantMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]

ROOT_URLCONF = "faso_isp_manager.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "faso_isp_manager.wsgi.application"

if _env_bool("USE_SQLITE", "0"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("POSTGRES_DB", "faso_isp"),
            "USER": os.environ.get("POSTGRES_USER", "faso_isp"),
            "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "faso_isp_secret"),
            "HOST": os.environ.get("POSTGRES_HOST", "localhost"),
            "PORT": os.environ.get("POSTGRES_PORT", "5432"),
            # Connexions persistantes : evite d'ouvrir/fermer une connexion
            # PostgreSQL a chaque requete (gros gain de latence).
            "CONN_MAX_AGE": int(os.environ.get("DB_CONN_MAX_AGE", "60")),
            "CONN_HEALTH_CHECKS": True,
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "fr-fr"
TIME_ZONE = "Africa/Ouagadougou"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "accounts.User"

# Intégrations monitoring (URLs internes Docker)
UPTIME_KUMA_URL = os.environ.get("UPTIME_KUMA_URL", "http://uptime-kuma:3001")
UPTIME_KUMA_SOCKET_URL = os.environ.get("UPTIME_KUMA_SOCKET_URL", "ws://uptime-kuma:3001/socket.io/")
ZABBIX_API_URL = os.environ.get("ZABBIX_API_URL", "http://zabbix-web:8080/api_jsonrpc.php")
ZABBIX_API_USER = os.environ.get("ZABBIX_API_USER", "Admin")
ZABBIX_API_PASSWORD = os.environ.get("ZABBIX_API_PASSWORD", "zabbix")

SNMP_COMMUNITY = os.environ.get("SNMP_COMMUNITY", "public")
UBNT_SNMP_RSSI_OID = os.environ.get(
    "UBNT_SNMP_RSSI_OID",
    "1.3.6.1.4.1.41112.1.4.5.1.5.1.2.1",
)
UBNT_SNMP_NOISE_OID = os.environ.get(
    "UBNT_SNMP_NOISE_OID",
    "1.3.6.1.4.1.41112.1.4.5.1.5.1.3.1",
)

# MikroTik RouterOS
MIKROTIK_DEFAULT_BRIDGE_NAME = os.environ.get("MIKROTIK_DEFAULT_BRIDGE_NAME", "bridge")
MIKROTIK_DEFAULT_USERNAME = os.environ.get("MIKROTIK_DEFAULT_SSH_USER", "admin")
MIKROTIK_SSH_TIMEOUT = int(os.environ.get("MIKROTIK_SSH_TIMEOUT", "25"))
MIKROTIK_FALLBACK_SSH_PASSWORD_ENV = os.environ.get("MIKROTIK_FALLBACK_SSH_PASSWORD_ENV", "")
MIKROTIK_SSH_KEY_PATH = os.environ.get("MIKROTIK_SSH_KEY_PATH", "/data/ssh-keys/server_key")
ROUTER_CONTROL_DRY_RUN = _env_bool("ROUTER_CONTROL_DRY_RUN", "0")
MIKROTIK_HOTSPOT_DEFAULT_PROFILE = os.environ.get("MIKROTIK_HOTSPOT_DEFAULT_PROFILE", "")
MIKROTIK_HOTSPOT_PROFILE_2H = os.environ.get("MIKROTIK_HOTSPOT_PROFILE_2H", "2h")
MIKROTIK_HOTSPOT_PROFILE_3H = os.environ.get("MIKROTIK_HOTSPOT_PROFILE_3H", "3h")
MIKROTIK_HOTSPOT_PROFILE_4H = os.environ.get("MIKROTIK_HOTSPOT_PROFILE_4H", "4h")
MIKROTIK_HOTSPOT_PROFILE_1D = os.environ.get("MIKROTIK_HOTSPOT_PROFILE_1D", "24h")
MIKROTIK_HOTSPOT_PROFILE_5J = os.environ.get("MIKROTIK_HOTSPOT_PROFILE_5J", "5j")
MIKROTIK_HOTSPOT_PROFILE_1W = os.environ.get("MIKROTIK_HOTSPOT_PROFILE_1W", "7j")
MIKROTIK_HOTSPOT_PROFILE_30J = os.environ.get("MIKROTIK_HOTSPOT_PROFILE_30J", "30j")
MIKROTIK_HOTSPOT_PROFILE_ILLIMITE = os.environ.get("MIKROTIK_HOTSPOT_PROFILE_ILLIMITE", "illimite")
MIKROTIK_HOTSPOT_SERVER = os.environ.get("MIKROTIK_HOTSPOT_SERVER", "hotspot1")

# Clé de chiffrement Fernet pour les credentials équipements (séparée de SECRET_KEY)
ENCRYPTION_KEY = os.environ.get("ENCRYPTION_KEY", "")

LOGIN_REDIRECT_URL = "accounts:home"
LOGIN_URL = "accounts:login"
LOGOUT_REDIRECT_URL = "accounts:login"

# django-q2 : planificateur de tâches (broker = PostgreSQL, pas de Redis requis)
Q_CLUSTER = {
    "name": "faso_isp",
    "orm": "default",
    "workers": 2,
    "timeout": 600,
    "retry": 900,
    "schedule_check": 10,
    "catch_up": False,
    "label": "Planificateur",
}

# Seuils RSSI Ubiquiti pour la santé PtP (valeur absolue dBm)
ZABBIX_PTP_RSSI_UP_THRESHOLD = int(os.environ.get("ZABBIX_PTP_RSSI_UP_THRESHOLD", "65"))
ZABBIX_PTP_RSSI_DEGRADED_THRESHOLD = int(os.environ.get("ZABBIX_PTP_RSSI_DEGRADED_THRESHOLD", "75"))

# ── django-axes : protection brute-force login ──
AXES_FAILURE_LIMIT = int(os.environ.get("AXES_FAILURE_LIMIT", "5"))
AXES_COOLOFF_TIME = 1  # heures avant déblocage automatique
AXES_LOCKOUT_PARAMETERS = ["username", "ip_address"]
AXES_RESET_ON_SUCCESS = True
AXES_ENABLE_ADMIN = True

# SaaS billing CinetPay
CINETPAY_API_KEY = os.environ.get("CINETPAY_API_KEY", "")
CINETPAY_SITE_ID = os.environ.get("CINETPAY_SITE_ID", "")
CINETPAY_NOTIFY_URL = os.environ.get("CINETPAY_NOTIFY_URL", "")
CINETPAY_RETURN_URL = os.environ.get("CINETPAY_RETURN_URL", "")
CINETPAY_MODE = os.environ.get("CINETPAY_MODE", "TEST")  # TEST ou PRODUCTION

# Mapbox GL JS (carte 3D satellite)
MAPBOX_ACCESS_TOKEN = os.environ.get("MAPBOX_ACCESS_TOKEN", "")

# WhatsApp via CallMeBot
WHATSAPP_CALLMEBOT_APIKEY = os.environ.get("WHATSAPP_CALLMEBOT_APIKEY", "")
WHATSAPP_DRY_RUN = _env_bool("WHATSAPP_DRY_RUN", "1")
WHATSAPP_WEBHOOK_VERIFY_TOKEN = os.environ.get("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "faest-webhook-secret")
WHATSAPP_ADMIN_NUMBER = os.environ.get("WHATSAPP_ADMIN_NUMBER", "")

# Gestion intelligente des fréquences Ubiquiti
FREQUENCY_AUTO_SWITCH = _env_bool("FREQUENCY_AUTO_SWITCH", "1")
FREQUENCY_MIN_SNR = int(os.environ.get("FREQUENCY_MIN_SNR", "15"))
FREQUENCY_MIN_SIGNAL = int(os.environ.get("FREQUENCY_MIN_SIGNAL", "-75"))
FREQUENCY_CHANGE_COOLDOWN_MINUTES = int(os.environ.get("FREQUENCY_CHANGE_COOLDOWN_MINUTES", "15"))
FREQUENCY_MAX_CHANGES_PER_HOUR = int(os.environ.get("FREQUENCY_MAX_CHANGES_PER_HOUR", "3"))


# ── Paiement en ligne des tickets Wi-Fi Zone (portail captif → CinetPay) ──
# Réutilise les identifiants CINETPAY_* ci-dessus. URL publique de base du site,
# utilisée pour construire les URL de notification/retour envoyées à CinetPay
# (doit être joignable depuis Internet). Vide = déduite de la requête entrante.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "")
# Base de l'API CinetPay (ne changez que pour un environnement dédié).
CINETPAY_API_BASE = os.environ.get("CINETPAY_API_BASE", "https://api-checkout.cinetpay.com/v2")
FREQUENCY_COMMANDS_VERIFIED = _env_bool("FREQUENCY_COMMANDS_VERIFIED", "0")
FREQUENCY_MIN_GAIN_DB = int(os.environ.get("FREQUENCY_MIN_GAIN_DB", "3"))
FREQUENCY_MEASUREMENT_MAX_AGE_HOURS = int(os.environ.get("FREQUENCY_MEASUREMENT_MAX_AGE_HOURS", "24"))
# JSON : {"identifiant_appareil": [fréquences validées sur le pays/modèle]}.
# Vide par défaut : aucune application réelle autorisée.
import json as _frequency_json
try:
    FREQUENCY_SOFT_APPLY_ALLOWED = _frequency_json.loads(os.environ.get("FREQUENCY_SOFT_APPLY_ALLOWED", "{}"))
except (ValueError, TypeError):
    FREQUENCY_SOFT_APPLY_ALLOWED = {}
try:
    FREQUENCY_FAST_APPLY_PLAN_HASHES = _frequency_json.loads(os.environ.get("FREQUENCY_FAST_APPLY_PLAN_HASHES", "{}"))
except (ValueError, TypeError):
    FREQUENCY_FAST_APPLY_PLAN_HASHES = {}
