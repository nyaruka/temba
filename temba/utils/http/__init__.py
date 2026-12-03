import requests

from django.conf import settings

from .logs import HttpLog  # noqa


def http_headers(extra=None):
    """
    Creates a dict of HTTP headers for outgoing requests
    """
    headers = settings.OUTGOING_REQUEST_HEADERS.copy()
    if extra:
        headers.update(extra)
    return headers


def untrusted_session() -> requests.Session:
    """
    Creates a session for requests to URLs that we don't control, e.g. ones given by users, which goes through the
    UNTRUSTED_HTTP_PROXY so that it can't be used to reach internal hosts. Every hop of a redirect goes through it too.
    """
    session = requests.Session()
    session.headers.update(http_headers())

    if settings.UNTRUSTED_HTTP_PROXY:
        session.proxies = {"http": settings.UNTRUSTED_HTTP_PROXY, "https": settings.UNTRUSTED_HTTP_PROXY}

        # otherwise proxy environment variables, e.g. NO_PROXY, could route some hosts around it
        session.trust_env = False

    return session
