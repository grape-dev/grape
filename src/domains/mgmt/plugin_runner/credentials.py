import urllib.parse

MASK = "***MASKED***"


def _secret_variants(secret: str) -> list[str]:
    variants = [secret]
    encoders = (
        lambda: urllib.parse.quote(secret, safe=""),
        lambda: urllib.parse.quote(secret, safe="/"),
        lambda: urllib.parse.quote_plus(secret),
    )
    for encode in encoders:
        try:
            quoted = encode()
        except Exception:
            continue
        if quoted != secret and quoted not in variants:
            variants.append(quoted)
    return variants


def redact(text, secrets) -> str:
    if text is None:
        return None
    text = str(text)
    for s in secrets or ():
        if not s:
            continue
        for variant in _secret_variants(str(s)):
            if variant in text:
                text = text.replace(variant, MASK)
    return text


def format_template(template: str, secret: str) -> str:
    return template.replace("{credential}", secret)


def build_env(auth: dict, secret: str) -> dict:
    return {env_name(auth): secret}


def env_name(auth: dict) -> str:
    return auth.get("env") or auth["credential"]


def build_query(auth: dict, secret: str) -> dict:
    return {env_name(auth): secret}


def build_headers(auth: dict, secret: str) -> dict:
    name = auth.get("header") or "Authorization"
    template = auth.get("template")
    value = format_template(template, secret) if template else secret
    return {name: value}


def build_argv(auth: dict, secret: str) -> list:
    template = auth.get("template")
    return [format_template(template, secret) if template else secret]
