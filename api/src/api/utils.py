from urllib.parse import quote


def artifact_url(dist_url_base: str, storage_path: str) -> str:
    base = dist_url_base.rstrip("/")
    encoded_path = quote(storage_path, safe="/+")
    return f"{base}/{encoded_path}"
