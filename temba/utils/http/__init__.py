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
    EGRESS_PROXY_URL so that it can't be used to reach internal hosts. Every hop of a redirect goes through it too.
    """
    session = requests.Session()
    session.headers.update(http_headers())

    if settings.EGRESS_PROXY_URL:
        session.proxies = {"http": settings.EGRESS_PROXY_URL, "https": settings.EGRESS_PROXY_URL}

        # otherwise proxy environment variables, e.g. NO_PROXY, could route some hosts around it
        session.trust_env = False

    return session
