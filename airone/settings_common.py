import errno
import json
import logging
import os
import subprocess
from typing import Any

import environ
from configurations import Configuration
from ddtrace import config, patch_all, tracer  # type: ignore[attr-defined]
from django.core.exceptions import ImproperlyConfigured

from airone.lib import devmode

env = environ.Env()
env.read_env(os.path.join(environ.Path(__file__) - 2, ".env"))

# Lite mode: no MySQL, no Elasticsearch, no RabbitMQ. See airone/lib/devmode.py.
LITE = devmode.is_lite()

#: Signing key used when AIRONE_SECRET_KEY is unset. It is published in this
#: repository, so it is only suitable for development, tests and lite mode.
DEFAULT_SECRET_KEY = "(ch@ngeMe)"

#: SECRET_KEY values that ship with the repository, the documentation or the
#: Helm chart. Anyone can read them, so signing with one is equivalent to
#: signing with no key at all and they must never reach production.
INSECURE_SECRET_KEYS = frozenset({DEFAULT_SECRET_KEY, "changeme"})


def ensure_secure_secret_key(secret_key: str | None) -> None:
    """Reject a missing or published SECRET_KEY.

    Everything Django signs (password-reset tokens and signed cookies among
    them) is only as secret as this key, so production must not start without a
    value an attacker cannot guess. The caller decides whether it is a
    production process; this function only judges the value itself.
    """
    if secret_key is None or secret_key.strip() in {"", *INSECURE_SECRET_KEYS}:
        raise ImproperlyConfigured(
            "AIRONE_SECRET_KEY is unset or set to a published default. "
            "Set it to a unique secret value (for example with "
            "django.core.management.utils.get_random_secret_key) before "
            "running the Prd configuration."
        )


class Common(Configuration):  # type: ignore[misc]
    # Build paths inside the project like this: os.path.join(BASE_DIR, ...)
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    # Quick-start development settings - unsuitable for production
    # See https://docs.djangoproject.com/en/1.11/howto/deployment/checklist/

    # SECURITY WARNING: keep the secret key used in production secret!
    # The Prd configuration refuses to start with the fallback below; see
    # ensure_secure_secret_key().
    SECRET_KEY = env.str("AIRONE_SECRET_KEY", DEFAULT_SECRET_KEY)

    # Celery settings
    #
    # Lite mode replaces RabbitMQ with kombu's in-process "memory" transport.
    # That reproduces the environment the test-suite is written against -- a
    # broker that accepts tasks and no worker that consumes them -- without a
    # container, so `.delay()` neither blocks on a connection nor runs inline.
    #
    # Set AIRONE_CELERY_EAGER=1 to execute tasks inline instead. That is what
    # the lite dev *server* wants (jobs actually complete), but it changes the
    # semantics tests rely on, so it is opt-in rather than implied by LITE.
    CELERY_BROKER_URL = env.str(
        "AIRONE_RABBITMQ_URL", "memory://" if LITE else "amqp://guest:guest@localhost//"
    )
    CELERY_TASK_ALWAYS_EAGER = env.bool("AIRONE_CELERY_EAGER", False)
    CELERY_TASK_EAGER_PROPAGATES = env.bool("AIRONE_CELERY_EAGER_PROPAGATES", False)

    #: Only add pickle to this list if your broker is secured
    #: from unwanted access (see userguide/security.html)
    CELERY_ACCEPT_CONTENT = ["json"]
    CELERY_TASK_SERIALIZER = "json"
    CELERY_BROKER_HEARTBEAT = 10

    # Host header validation. Production must set AIRONE_ALLOWED_HOSTS to the
    # real service hostnames (comma separated); "*" disables Django's Host
    # header validation entirely. The first concrete hostname also drives the
    # domain of externally-visible links (see airone.lib.canonical); without
    # one, password reset emails are only sent for requests to localhost.
    ALLOWED_HOSTS = env.list("AIRONE_ALLOWED_HOSTS", default=["*"])

    # https://github.com/adamchainz/django-cors-headers
    # No origins are allowed by default; set AIRONE_CORS_ALLOWED_ORIGINS to a
    # comma-separated list of origins (e.g. "https://example.com,https://foo.example.com")
    # to enable cross-origin requests from those hosts.
    CORS_ALLOWED_ORIGINS = env.list("AIRONE_CORS_ALLOWED_ORIGINS", default=[])
    CORS_ALLOW_CREDENTIALS = env.bool("AIRONE_CORS_ALLOW_CREDENTIALS", False)
    CORS_ALLOW_METHODS = env.list(
        "AIRONE_CORS_ALLOW_METHODS",
        default=["DELETE", "GET", "OPTIONS", "PATCH", "POST", "PUT"],
    )

    # Application definition

    # Plugin system configuration
    ENABLED_PLUGINS = env.list("ENABLED_PLUGINS", default=[])

    INSTALLED_APPS = [
        "common",
        "user",
        "group",
        "entity",
        "acl",
        "dashboard",
        "entry",
        "job",
        "webhook",
        "role",
        "django.contrib.admin",
        "django.contrib.auth",
        "django.contrib.contenttypes",
        "django.contrib.sessions",
        "django.contrib.messages",
        "django.contrib.staticfiles",
        "django.contrib.humanize",
        "import_export",
        "rest_framework",
        "rest_framework.authtoken",
        "drf_spectacular",
        "django_filters",
        "corsheaders",
        "social_django",
        "simple_history",
        "storages",
        "trigger",
        "category",
        "isolation",
    ]

    # Existing custom_view support (maintained with legacy CUSTOM_TASKS)
    if os.path.exists(BASE_DIR + "/custom_view"):
        INSTALLED_APPS.append("custom_view")

    # Auto-add plugins from ENABLED_PLUGINS
    # Convention: "foo-bar" → "pagoda_foo_bar_plugin"
    # NOTE: Plugins must be registered before 'job' app to ensure their ready() is called
    # before PluginTaskRegistry.validate_all() in job/apps.py
    job_index = INSTALLED_APPS.index("job") if "job" in INSTALLED_APPS else len(INSTALLED_APPS)
    for plugin_name in ENABLED_PLUGINS:
        plugin_module = "pagoda_" + plugin_name.replace("-", "_") + "_plugin"
        if plugin_module not in INSTALLED_APPS:
            INSTALLED_APPS.insert(job_index, plugin_module)
            job_index += 1  # Keep job at the same relative position

    IFRAME_ALLOWED_ORIGINS = env.list("AIRONE_IFRAME_ALLOWED_ORIGINS", default=[])

    MIDDLEWARE = [
        "django.middleware.security.SecurityMiddleware",
        "corsheaders.middleware.CorsMiddleware",
        "whitenoise.middleware.WhiteNoiseMiddleware",
        "airone.middleware.log.LoggingRequestMiddleware",
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
        # Responses run in reverse order: adjust framing after the default protection.
        "airone.middleware.iframe.IframePolicyMiddleware",
        "django.middleware.clickjacking.XFrameOptionsMiddleware",
        "social_django.middleware.SocialAuthExceptionMiddleware",
        "airone.lib.multidb.AironePinningRouterMiddleware",
        "airone.middleware.gate_keeper.URLGateKeeper",
        "simple_history.middleware.HistoryRequestMiddleware",
    ] + env.list("AIRONE_MIDDLEWARE", None, [])

    # SECURITY WARNING: don't run with debug turned on in production!
    DEBUG = env.bool("AIRONE_DEBUG", False)
    if env.bool("AIRONE_DEBUG", False):
        INTERNAL_IPS = ["127.0.0.1"]
        INSTALLED_APPS.append("debug_toolbar")
        MIDDLEWARE.append("debug_toolbar.middleware.DebugToolbarMiddleware")

    ROOT_URLCONF = "airone.urls"

    PROJECT_PATH = os.path.realpath(os.path.dirname(__file__))
    TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [
                PROJECT_PATH + "/../custom_view/templates/",
                PROJECT_PATH + "/../templates/",
            ],
            "APP_DIRS": True,
            "OPTIONS": {
                "context_processors": [
                    "django.template.context_processors.debug",
                    "django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth",
                    "django.contrib.messages.context_processors.messages",
                    "social_django.context_processors.backends",
                    "social_django.context_processors.login_redirect",
                ],
            },
        },
    ]

    WSGI_APPLICATION = "airone.wsgi.application"

    # https://docs.djangoproject.com/en/2.2/ref/settings/#secure-proxy-ssl-header
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

    # https://docs.djangoproject.com/en/3.2/ref/settings/#use-x-forwarded-port
    USE_X_FORWARDED_PORT = True

    # https://docs.djangoproject.com/en/3.2/ref/settings/#session-cookie-secure
    # The lite dev server speaks plain HTTP on localhost; leaving this on would
    # make the browser drop the session cookie and every login silently fail.
    SESSION_COOKIE_SECURE = env.bool("AIRONE_SSL_ENABLE", not LITE)

    # Set AIRONE_SESSION_COOKIE_SAMESITE to Lax, Strict, or the string None.
    SESSION_COOKIE_SAMESITE = env.str("AIRONE_SESSION_COOKIE_SAMESITE", "Lax")

    # https://docs.djangoproject.com/en/3.2/ref/middleware/#http-strict-transport-security
    SECURE_HSTS_PRELOAD = True
    SECURE_HSTS_SECONDS = 1209600

    # Database
    # https://docs.djangoproject.com/en/1.11/ref/settings/#databases

    # Lite mode defaults to a per-checkout SQLite file so that concurrent
    # worktrees never share (or corrupt) each other's database.
    DATABASES = {
        "default": env.db(
            "AIRONE_MYSQL_MASTER_URL",
            devmode.sqlite_url()
            if LITE
            else "mysql://airone:password@127.0.0.1:3306/airone?charset=utf8mb4",
        )
    }

    if DATABASES["default"].get("ENGINE") == "django.db.backends.sqlite3":
        if LITE:
            # Only lite mode keeps a database file; tools/test_local.sh --sqlite
            # runs in memory and should not leave a state directory behind.
            devmode.ensure_state_dir()
        # Swap in the MySQL-flavoured SQLite backend (integer ranges and
        # case-insensitive text) so any SQLite run -- lite mode or
        # tools/test_local.sh --sqlite -- agrees with MySQL on validation and
        # name lookups. See airone/db/backends/sqlite_pagoda/base.py.
        DATABASES["default"]["ENGINE"] = env.str(
            "AIRONE_SQLITE_ENGINE", "airone.db.backends.sqlite_pagoda"
        )
        # WAL keeps readers from blocking on the writer, and a generous busy
        # timeout absorbs the lock contention that eager Celery tasks would
        # otherwise hit while a request is mid-transaction.
        DATABASES["default"].setdefault("OPTIONS", {})
        DATABASES["default"]["OPTIONS"].update(
            {
                "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
                "transaction_mode": "IMMEDIATE",
                "timeout": 20,
            }
        )

    DATABASE_ROUTERS = ["multidb.PinningReplicaRouter"]
    REPLICA_DATABASES = ["default"]
    MULTIDB_PINNING_SECONDS = 5
    MULTIDB_PINNING_COOKIE = "just_updated"

    if os.environ.get("AIRONE_MYSQL_SLAVE_URL", False):
        DATABASES["slave"] = env.db("AIRONE_MYSQL_SLAVE_URL")
        REPLICA_DATABASES = ["slave"]

    # Password validation
    # https://docs.djangoproject.com/en/1.11/ref/settings/#auth-password-validators

    AUTH_PASSWORD_VALIDATORS = [
        {
            "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
        },
        {
            "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        },
        {
            "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
        },
        {
            "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
        },
    ]

    # Internationalization
    # https://docs.djangoproject.com/en/1.11/topics/i18n/

    LANGUAGE_CODE = "en-us"

    TIME_ZONE = "Asia/Tokyo"

    USE_I18N = True

    USE_TZ = True

    # Static files (CSS, JavaScript, Images)
    # http://whitenoise.evans.io/en/stable/django.html

    STATIC_URL = "/static/"
    STATICFILES_DIRS = [
        os.path.join(BASE_DIR, "static"),
    ]
    # Add custom_view/static only if the directory exists (same pattern as line 74-75)
    _custom_static = os.path.join(BASE_DIR, "custom_view/static")
    if os.path.exists(_custom_static):
        STATICFILES_DIRS.append(_custom_static)
    STATIC_ROOT = os.path.join(BASE_DIR, "static_root")
    MEDIA_ROOT = env.str(
        "AIRONE_FILE_STORE_PATH",
        os.path.join(devmode.state_dir(), "media") if LITE else "/tmp/airone_app",
    )

    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
        },
    }
    if env.bool("AIRONE_STORAGE_ENABLE", False):
        STORAGES["default"] = {
            "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
        }
        AWS_ACCESS_KEY_ID = env.str("AIRONE_STORAGE_ACCESS_KEY", "")
        AWS_SECRET_ACCESS_KEY = env.str("AIRONE_STORAGE_SECRET_ACCESS_KEY", "")
        AWS_STORAGE_BUCKET_NAME = env.str("AIRONE_STORAGE_BUCKET_NAME", "")

    LOGIN_REDIRECT_URL = "/ui/"

    # global settings for AirOne
    AIRONE: dict[str, Any] = {
        "CONCURRENCY": 1,
        "VERSION": "unknown",
        "AUTO_COMPLEMENT_USER": "auto_complementer",
        "EXTENSIONS": env.list("AIRONE_EXTENSIONS", None, ""),
        "TITLE": env.str("AIRONE_TITLE", "Pagoda"),
        "SUBTITLE": env.str("AIRONE_SUBTITLE", "SubTitle, Please change it"),
        "NOTE_DESC": env.str("AIRONE_NOTE_DESC", "Description, Please change it"),
        "NOTE_LINK": env.str("AIRONE_NOTE_LINK", ""),
        "SSO_DESC": env.str("AIRONE_SSO_DESC", "SSO"),
        "LEGACY_UI_DISABLED": env.bool("AIRONE_LEGACY_UI_DISABLED", False),
        "PASSWORD_RESET_DISABLED": env.bool("AIRONE_PASSWORD_RESET_DISABLED", False),
        "CHECK_TERM_SERVICE": env.bool("AIRONE_CHECK_TERM_SERVICE", False),
        "TERMS_OF_SERVICE_URL": env.str("AIRONE_TERMS_OF_SERVICE_URL", "#"),
        "HEADER_COLOR": env.str("AIRONE_HEADER_COLOR", None),
        "EXTENDED_HEADER_MENUS": json.loads(
            env.str(
                "EXTENDED_HEADER_MENUS",
                json.dumps([]),
            ).strip()
            or "[]"
        ),
        # This is the general parameter that would be passed to custom-views from external world
        "EXTENDED_GENERAL_PARAMETERS": json.loads(
            env.str(
                "EXTENDED_GENERAL_PARAMETERS",
                json.dumps({}),
            ).strip()
            or "{}"
        ),
        # This is an example to set EXTENDED_HEADER_MENUS
        # "EXTENDED_HEADER_MENUS": json.loads(env.str(
        #    "EXTENDED_HEADER_MENUS",
        #    json.dumps([
        #        {
        #            "name": "Links",
        #            "children": [
        #                {"name": "linkA", "url": "https://example.com"},
        #            ],
        #        }
        #    ]),
        # )),
        # Plugin system configuration
        "PLUGINS": {
            "ENABLED": bool(ENABLED_PLUGINS),
        },
        # Frontend plugin entity override configuration
        # Format: { "entityId": { "plugin": "plugin-id", "pages": ["entry.list"] } }
        #
        # TEST CONFIG: Entity ID "9681" uses sample plugin for entry.list page.
        # Change the ID to match your test entity, or set FRONTEND_PLUGIN_ENTITY_OVERRIDES env var.
        # To disable: set FRONTEND_PLUGIN_ENTITY_OVERRIDES='{}'
        "FRONTEND_PLUGIN_ENTITY_OVERRIDES": json.loads(
            env.str(
                "FRONTEND_PLUGIN_ENTITY_OVERRIDES",
                json.dumps({"9681": {"plugin": "sample", "pages": ["entry.list"]}}),
            ).strip()
            or "{}"
        ),
        # Backend plugin entity override configuration
        # Format: { "entityId": { "plugin": "plugin-id", "operations": ["create", "update"],
        #                         "params": { "key": "value" } } }
        #
        # Example: Override Service entity (ID 42) with cross-entity-sample plugin
        # BACKEND_PLUGIN_ENTITY_OVERRIDES='{"42":{"plugin":"cross-entity-sample",
        #   "operations":["create","update"],"params":{"configuration_entity_id":99}}}'
        # To disable: set BACKEND_PLUGIN_ENTITY_OVERRIDES='{}'
        "BACKEND_PLUGIN_ENTITY_OVERRIDES": json.loads(
            env.str(
                "BACKEND_PLUGIN_ENTITY_OVERRIDES",
                json.dumps({}),
            ).strip()
            or "{}"
        ),
    }

    # flags to enable/disable AirOne core features
    AIRONE_FLAGS: dict[str, bool] = {
        "WEBHOOK": env.bool("AIRONE_FLAGS_WEBHOOK", True),
        "HELP_ICON": env.bool("AIRONE_HELP_ICON", False),
    }

    # Opt-in secure transport for webhooks (public destinations only, verified HTTPS,
    # no redirects). Disabled by default to keep existing webhooks working.
    # See docs/content/advanced/webhooks.md.
    WEBHOOK_SECURE_TRANSPORT = env.bool("AIRONE_WEBHOOK_SECURE_TRANSPORT", False)

    try:
        proc = subprocess.Popen(
            "cd %s && git tag --points-at | grep -v pagoda-core- | head -1" % BASE_DIR,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        outs, errs = proc.communicate(timeout=1)
        # if `git describe --tags` prints some string to stdout, use the result as version
        # else use 'unknown' as version (e.g. untagged git repository)
        if outs:
            AIRONE["VERSION"] = outs.decode("utf-8").strip()
        else:
            logging.getLogger(__name__).warning("could not describe airone version from git")

        # create a directory to store temporary file for applications
        if not os.path.exists(MEDIA_ROOT):
            os.makedirs(MEDIA_ROOT)

    except OSError as e:
        # errno.ENOENT is the errno of FileNotFoundError
        if e.errno == errno.ENOENT:
            # do nothing and use 'unknown' as version when git does not exists
            logging.getLogger(__name__).warning("git command not found.")

    _es_default_index = "airone-%s" % devmode.namespace() if LITE else "airone"
    ES_CONFIG = env.search_url(
        "AIRONE_ELASTICSEARCH_URL",
        f"elasticsearch://airone:password@localhost:9200/{_es_default_index}",
    )
    _es_hosts = env.list("AIRONE_ELASTICSEARCH_HOSTS", default=[])
    ES_CONFIG["URL"] = _es_hosts or [ES_CONFIG["URL"]]
    ES_CONFIG.update(
        {
            "MAXIMUM_RESULTS_NUM": 500000,
            "MAXIMUM_NESTED_OBJECT_NUM": 999999,
            "TIMEOUT": None,
            # "inmemory" runs the index inside this process (see
            # airone/lib/es_inmemory.py); "http" talks to a real cluster.
            # Lite mode defaults to in-memory but can be pointed at a shared
            # container with AIRONE_ES_BACKEND=http, in which case the
            # per-checkout index name above keeps worktrees from colliding.
            "BACKEND": env.str("AIRONE_ES_BACKEND", "inmemory" if LITE else "http"),
            # Where the in-memory backend mirrors its documents so a dev server
            # restart does not silently empty the search index. Tests clear
            # this (see AironeTestCase) to stay isolated.
            "PERSIST_PATH": os.path.join(devmode.state_dir(), "es") if LITE else None,
        }
    )

    AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]
    AUTH_CONFIG: dict[str, dict[str, Any]] = {"LDAP": {}}

    # Note: Disable LDAP authentication by default in the mean time.
    if env.bool("AIRONE_LDAP_ENABLE", False):
        AUTHENTICATION_BACKENDS.append("airone.auth.ldap.LDAPBackend")
        AUTH_CONFIG = {
            "LDAP": {
                "SERVER_ADDRESS": env.str("AIRONE_LDAP_SERVER", "localhost"),
                "USER_FILTER": env.str(
                    "AIRONE_LDAP_FILTER", "sn={username},ou=User,dc=example,dc=com"
                ),
            }
        }

    # Note: Disable SSO authentication by default in the mean time.
    # (c.f. https://python-social-auth.readthedocs.io/en/latest/backends/saml.html)
    if env.bool("AIRONE_SSO_ENABLE", False):
        AUTHENTICATION_BACKENDS.append("social_core.backends.saml.SAMLAuth")
        SOCIAL_AUTH_SAML_SP_ENTITY_ID = env.str("AIRONE_SSO_URL", "")
        SOCIAL_AUTH_SAML_SP_PRIVATE_KEY = env.str("AIRONE_SSO_PRIVATE_KEY", "")
        SOCIAL_AUTH_SAML_SP_PUBLIC_CERT = env.str("AIRONE_SSO_PUBLIC_CERT", "")
        SOCIAL_AUTH_SAML_ORG_INFO = {
            "en-US": {
                "name": "airone",
                "displayname": env.str("AIRONE_SSO_DISPLAY_NAME", ""),
                "url": env.str("AIRONE_SSO_URL", ""),
            }
        }
        SOCIAL_AUTH_SAML_TECHNICAL_CONTACT = {
            "givenName": env.str("AIRONE_SSO_CONTACT_NAME", ""),
            "emailAddress": env.str("AIRONE_SSO_CONTACT_EMAIL", ""),
        }
        SOCIAL_AUTH_SAML_SUPPORT_CONTACT = {
            "givenName": env.str("AIRONE_SSO_CONTACT_NAME", ""),
            "emailAddress": env.str("AIRONE_SSO_CONTACT_EMAIL", ""),
        }
        SOCIAL_AUTH_SAML_ENABLED_IDPS = {
            env.str("AIRONE_SSO_PROVIDER", ""): {
                "entity_id": env.str("AIRONE_SSO_ENTITY_ID", ""),
                "url": env.str("AIRONE_SSO_LOGIN_URL", ""),
                "x509cert": env.str("AIRONE_SSO_X509_CERT", "", True),
                "attr_user_permanent_id": env.str("AIRONE_SSO_USER_ID", ""),
                "attr_username": env.str("AIRONE_SSO_USER_ID", ""),
                "attr_email": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
            }
        }
        SOCIAL_AUTH_CLEAN_USERNAMES = False

        SOCIAL_AUTH_PIPELINE = (
            "social_core.pipeline.social_auth.social_details",
            "social_core.pipeline.social_auth.social_uid",
            "social_core.pipeline.social_auth.auth_allowed",
            "social_core.pipeline.social_auth.social_user",
            "airone.auth.social_auth.create_user",
            # 'social_core.pipeline.user.get_username',
            # 'social_core.pipeline.user.create_user',
            "social_core.pipeline.social_auth.associate_user",
            "social_core.pipeline.social_auth.load_extra_data",
            "social_core.pipeline.user.user_details",
        )

    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
    ADMINS = [("Admin", "localhost@localdomain")]

    # email
    if env.bool("AIRONE_EMAIL_ENABLE", False):
        EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
        EMAIL_HOST = env.str("AIRONE_EMAIL_HOST", "localhost")
        EMAIL_PORT = env.str("AIRONE_EMAIL_PORT", "25")
        EMAIL_HOST_USER = env.str("AIRONE_EMAIL_HOST_USER", "")
        EMAIL_HOST_PASSWORD = env.str("AIRONE_EMAIL_HOST_PASSWORD", "")
        EMAIL_USE_TLS = env.bool("AIRONE_EMAIL_USE_TLS", False)
        SERVER_EMAIL = env.str("AIRONE_EMAIL_FROM", "localhost@localdomain")
        ADMINS = [x.split(":") for x in env.list("AIRONE_EMAIL_ADMINS")]

    LOGGING: dict[str, Any] = {
        "version": 1,
        "disable_existing_loggers": True,
        "formatters": {
            "all": {
                "format": "\t".join(
                    [
                        "[%(levelname)s]",
                        "asctime:%(asctime)s",
                        "module:%(module)s",
                        "message:%(message)s",
                        "process:%(process)d",
                        "thread:%(thread)d",
                    ]
                )
            }
        },
        "handlers": {
            "file": {
                "level": "INFO",
                "class": "logging.FileHandler",
                "filename": os.path.join(BASE_DIR, "logs/django.log"),
                "formatter": "all",
            },
            "console": {
                "level": "INFO",
                "class": "logging.StreamHandler",
                "formatter": "all",
            },
        },
        "loggers": {
            "airone": {
                "handlers": ["console"],
                "level": "INFO",
                "propagate": False,
            },
            "celery": {
                "handlers": ["console"],
                "level": "INFO",
                "propagate": True,
            },
        },
    }
    # If log dir is not exists create it.
    if not os.path.exists(os.path.dirname(LOGGING["handlers"]["file"]["filename"])):
        os.makedirs(os.path.dirname(LOGGING["handlers"]["file"]["filename"]))

    DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

    AUTH_USER_MODEL = "user.User"

    REST_FRAMEWORK = {
        "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
        "DEFAULT_AUTHENTICATION_CLASSES": [
            "rest_framework.authentication.SessionAuthentication",
            "api_v1.auth.AironeTokenAuth",
        ],
        "DEFAULT_PERMISSION_CLASSES": [
            "rest_framework.permissions.IsAuthenticated",
        ],
        "PAGE_SIZE": 30,
        "EXCEPTION_HANDLER": "airone.lib.drf.custom_exception_handler",
        # DRF 3.18 switched ListSerializer errors from a positional list to an
        # index-keyed dict. Keep the list shape that API clients (including the
        # frontend's indexed-error handling) rely on. Removed in DRF 3.20.
        "LIST_SERIALIZER_ERRORS_AS_DICT": False,
    }

    # Silence rest_framework.W001 warning
    # PAGE_SIZE is used by views with explicit pagination_class settings
    SILENCED_SYSTEM_CHECKS = ["rest_framework.W001"]

    SPECTACULAR_SETTINGS: dict[str, list[str]] = {
        "PREPROCESSING_HOOKS": [],
        # to omit drf_spectacular.hooks.postprocess_schema_enums
        "POSTPROCESSING_HOOKS": [],
    }

    # datadog
    if env.bool("AIRONE_DATADOG_ENABLE", False):
        tracer.set_tags(env.dict("AIRONE_DATADOG_TAG", dict, {"env": "airone"}))
        config.django["service_name"] = "airone"
        config.django["cache_service_name"] = "cache"
        config.django["database_service_name"] = "db"
        config.django["instrument_databases"] = True
        config.django["instrument_caches"] = True
        config.django["instrument_middleware"] = False
        config.django["trace_query_string"] = True
        config.celery["distributed_tracing"] = True

        patch_all(mysql=False, mysqldb=False, pymysql=False, botocore=False, logging=True)

        LOGGING["formatters"]["all"]["format"] = "\t".join(
            [
                "[%(levelname)s]",
                "asctime:%(asctime)s",
                "module:%(module)s",
                "message:%(message)s",
                "process:%(process)d",
                "thread:%(thread)d",
                "dd.trace_id:%(dd.trace_id)s",
                "dd.span_id:%(dd.span_id)s",
            ]
        )

    # Dynamic record number limitations on model level validation (None means unlimited)
    MAX_ENTITIES: int | None = env.int("AIRONE_MAX_ENTITIES", None)
    MAX_ATTRIBUTES_PER_ENTITY: int | None = env.int("AIRONE_MAX_ATTRIBUTES_PER_ENTITY", None)
    MAX_ENTRIES: int | None = env.int("AIRONE_MAX_ENTRIES", None)
    MAX_USERS: int | None = env.int("AIRONE_MAX_USERS", None)
    MAX_GROUPS: int | None = env.int("AIRONE_MAX_GROUPS", None)
    MAX_ROLES: int | None = env.int("AIRONE_MAX_ROLES", None)

    # Plugin job operation ID range assignment
    # Changing an assigned range will break task history behavior, so modify existing settings
    # carefully
    # Format: "plugin-id": (range_start, range_end)
    # Example: "hello-world": (5000, 5099) → reserves 100 task slots
    # Note: custom_view is managed by the legacy CUSTOM_TASKS constant and not listed here
    # Environment variable example: PLUGIN_OPERATION_ID_CONFIG='{"hello-world": [5000, 5099]}'
    _raw_plugin_config = json.loads(
        env.str(
            "PLUGIN_OPERATION_ID_CONFIG",
            json.dumps({}),
        ).strip()
        or "{}"
    )
    PLUGIN_OPERATION_ID_CONFIG: dict[str, tuple[int, int]] = {
        plugin_id: tuple(range_values) for plugin_id, range_values in _raw_plugin_config.items()
    }
