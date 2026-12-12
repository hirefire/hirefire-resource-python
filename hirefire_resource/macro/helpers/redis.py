from hirefire_resource import identity


def redis_tls_options(url: str) -> dict[str, str]:
    if url.lower().startswith("rediss://") and identity.heroku_dyno() is not None:
        return {"ssl_cert_reqs": "none"}
    return {}
