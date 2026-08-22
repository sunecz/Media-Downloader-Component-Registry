from litestar.logging.config import LoggingConfig

LOGGING_CONFIG = LoggingConfig(
    root={
        "handlers": ["queue_listener"],
        "level": "INFO",
    },
    loggers={
        "litestar": {
            "level": "INFO",
            "handlers": ["queue_listener"],
            "propagate": False,
        },
        "_granian": {
            "level": "INFO",
            "handlers": ["queue_listener"],
            "propagate": False,
        },
        "granian.access": {
            "level": "INFO",
            "handlers": ["queue_listener"],
            "propagate": False,
        },
        "sqlalchemy": {
            "level": "INFO",
            "handlers": ["queue_listener"],
            "propagate": False,
        },
    },
    log_exceptions="always",
)

get_logger = LOGGING_CONFIG.configure()
