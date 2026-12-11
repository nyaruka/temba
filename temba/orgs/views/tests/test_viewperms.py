import difflib
import os
from pathlib import Path
from re import _constants as sre, _parser as sre_parser
from unittest.mock import patch

from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.base import SessionBase
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import RequestFactory
from django.urls import URLResolver, get_resolver

from temba.api.models import APIPermission
from temba.orgs.models import OrgRole
from temba.orgs.views.mixins import OrgObjPermsMixin, OrgPermsMixin
from temba.tests import TembaTest
from temba.utils.views.mixins import StaffOnlyMixin

SNAPSHOT_PATH = Path(__file__).parent / "viewperms.txt"
UPDATE_ENV = "TEMBA_UPDATE_VIEWPERMS"

ROLES = (OrgRole.ADMINISTRATOR, OrgRole.EDITOR, OrgRole.OPERATOR)
API_METHODS = ("GET", "POST", "PUT", "DELETE")
ALLOWED_STATUS = 299  # returned by API handlers in place of doing anything


def walk_urls(resolver=None):
    """
    Yields (name, pattern) for every URL pattern
    """
    for p in (resolver or get_resolver()).url_patterns:
        if isinstance(p, URLResolver):
            yield from walk_urls(p)
        else:
            yield p.name, p


def sample(regex: str) -> str:
    """
    Generates a short string that matches the given regex - used to fake URL kwargs, so nothing it identifies exists
    """

    def gen(items) -> str:
        out = ""
        for op, av in items:
            if op is sre.LITERAL:
                out += chr(av)
            elif op is sre.IN:
                out += "x" if av[0][0] is sre.NEGATE else gen(av[:1])
            elif op is sre.RANGE:
                out += chr(av[0])
            elif op is sre.CATEGORY:
                out += "1" if av is sre.CATEGORY_DIGIT else "x"
            elif op in (sre.ANY, sre.NOT_LITERAL):
                out += "x"
            elif op is sre.BRANCH:
                out += gen(av[1][0])
            elif op is sre.SUBPATTERN:
                out += gen(av[3])
            elif op in (sre.MAX_REPEAT, sre.MIN_REPEAT):
                out += gen(av[2]) * max(av[0], 1)
        return out

    return gen(sre_parser.parse(regex))


def fake_kwargs(pattern) -> dict:
    """
    Generates kwargs for a URL pattern which match its regex
    """
    regex = pattern.pattern.regex
    return {k: v for k, v in regex.search(sample(regex.pattern)).groupdict().items() if v is not None}


def custom_check(view_class) -> str:
    """
    Gets the name of the class which overrides the standard workspace permission check of the given view, if any
    """
    for cls in view_class.__mro__:
        if cls in (OrgObjPermsMixin, OrgPermsMixin):
            break
        if "has_permission" in cls.__dict__:
            return cls.__qualname__
    return ""


def api_custom_check(view_class) -> str:
    """
    Gets the name of the class which adds its own checks to the permission check of the given API endpoint, if any
    """
    for cls in view_class.__mro__:
        if cls.__module__.startswith("rest_framework."):
            break
        if "check_permissions" in cls.__dict__:
            return cls.__qualname__
    return ""


def web_views() -> list:
    """
    Gets (name, view_class, pattern) for each web view which uses workspace permissions or is staff only
    """
    views = []
    for name, pattern in walk_urls():
        view_class = getattr(pattern.callback, "view_class", None)
        if isinstance(view_class, type) and issubclass(view_class, (OrgPermsMixin, StaffOnlyMixin)):
            views.append((name, view_class, pattern))
    return sorted(views, key=lambda v: v[0])


def api_views() -> list:
    """
    Gets (name, view_class, pattern) for each API endpoint which checks permissions with APIPermission
    """
    views = []
    for name, pattern in walk_urls():
        view_class = getattr(pattern.callback, "cls", None)
        is_api = isinstance(view_class, type) and APIPermission in getattr(view_class, "permission_classes", ())

        # each endpoint also has a pattern without a format suffix, which is its docs
        if is_api and "format" in pattern.pattern.regex.groupindex:
            views.append((name, view_class, pattern))
    return sorted(views, key=lambda v: v[0])


def web_permission(view_class) -> str | None:
    """
    Gets the permission a web view requires, or None if it's only decided per request
    """
    perm = getattr(view_class, "permission", None)
    return perm if isinstance(perm, str) else None


def api_permission(view_class, method: str) -> str | None:
    """
    Gets the permission an API endpoint requires for the given method, or None if it doesn't allow that method
    """
    view = view_class()
    if method not in view.allowed_methods:
        return None
    if hasattr(view, "permission"):
        return view.permission
    return APIPermission.perms_map[method] % {
        "app_label": view.model._meta.app_label,
        "model_name": view.model._meta.model_name,
    }


def roles_column(has_perm) -> str:
    return " ".join(r.code if has_perm(r) else "-" for r in ROLES)


class ViewPermissionsTest(TembaTest):
    """
    Checks who can reach every view centrally, so individual view tests needn't each check that anonymous users and
    roles without the view's permission are turned away. Those checks call views directly rather than through the
    test client, which keeps them cheap - only the cross-workspace checks need real objects, and those stay with each
    view's own tests.

    The snapshot (viewperms.txt) lists each view's permission and which roles hold it (A=administrator, E=editor,
    T=operator), so any change to who can reach which view shows up as a diff. Views marked with a class override the
    permission check there, so their own tests must cover it. Rerun with TEMBA_UPDATE_VIEWPERMS=1 to rewrite the
    snapshot after an intended change.
    """

    def setUp(self):
        super().setUp()

        self.role_users = {
            OrgRole.ADMINISTRATOR: self.admin,
            OrgRole.EDITOR: self.editor,
            OrgRole.OPERATOR: self.operator,
        }

    def get_snapshot(self) -> str:
        lines = ["# web view | permission | roles | overridden by"]

        for name, view_class, pattern in web_views():
            if issubclass(view_class, StaffOnlyMixin):
                perm, roles, custom = "(staff)", "- - -", ""
            else:
                perm = web_permission(view_class)
                roles = roles_column(lambda r: perm and r.has_perm(perm))
                custom = custom_check(view_class)
                if not perm:
                    perm, roles, custom = "(per request)", "? ? ?", view_class.__qualname__

            lines.append(" | ".join([name, perm, roles] + ([custom] if custom else [])))

        lines += ["", "# API endpoint | method | permission | roles | with checks added by"]

        for name, view_class, pattern in api_views():
            for method in API_METHODS:
                if perm := api_permission(view_class, method):
                    roles = roles_column(lambda r: r.has_api_perm(perm))
                    custom = api_custom_check(view_class)
                    lines.append(" | ".join([name, method, perm, roles] + ([custom] if custom else [])))

        return "\n".join(lines) + "\n"

    def test_snapshot(self):
        actual = self.get_snapshot()

        if os.environ.get(UPDATE_ENV):  # pragma: no cover
            SNAPSHOT_PATH.write_text(actual)

        expected = SNAPSHOT_PATH.read_text()
        if actual != expected:  # pragma: no cover
            diff = "".join(
                difflib.unified_diff(expected.splitlines(True), actual.splitlines(True), "snapshot", "actual")
            )
            self.fail(f"view permissions have changed - if intended, rerun with {UPDATE_ENV}=1:\n{diff}")

    def call_web_view(self, pattern, user, org=None, url_kwargs=None) -> str:
        """
        Calls a web view directly, without middleware, and says what it did
        """
        request = RequestFactory().get(f"/{pattern.name}/")
        request.user = user or AnonymousUser()
        request.org = org
        request.is_servicing = False
        request.branding = settings.BRAND
        request.session = SessionBase()
        request._messages = FallbackStorage(request)

        try:
            response = pattern.callback(request, **(fake_kwargs(pattern) | (url_kwargs or {})))
        except PermissionDenied:
            return "denied"

        if response.status_code == 302 and response.url.startswith(settings.LOGIN_URL):
            return "login"
        return str(response.status_code)  # pragma: no cover

    def call_api_view(self, pattern, method: str, user, org=None) -> int:
        """
        Calls an API endpoint directly, without middleware, and returns the status code - with the method's handler
        replaced, so that a request which gets past the permission checks doesn't do anything
        """
        request = APIRequestFactory().generic(method, f"/{pattern.name}/", HTTP_X_FORWARDED_HTTPS="https")
        request.user = user or AnonymousUser()
        request.org = org
        request.is_servicing = False

        def handler(*args, **kwargs):
            return Response(status=ALLOWED_STATUS)

        with patch.object(pattern.callback.cls, method.lower(), handler):
            return pattern.callback(request, **fake_kwargs(pattern)).status_code

    def test_web_views(self):
        # some views look up their org from the URL before checking permissions
        url_kwargs = {"flows.flow_assets": {"org": self.org.id}}

        for name, view_class, pattern in web_views():
            kwargs = url_kwargs.get(name, {})

            # anonymous users are always sent to login
            self.assertEqual("login", self.call_web_view(pattern, None, url_kwargs=kwargs), f"{name} as anonymous")

            staff_only = issubclass(view_class, StaffOnlyMixin)
            perm = web_permission(view_class)

            # views which check permissions their own way have to be tested by their own tests
            if not staff_only and (not perm or custom_check(view_class)):
                continue

            # users whose role doesn't have the permission are denied
            for role, user in self.role_users.items():
                if staff_only or not role.has_perm(perm):
                    outcome = self.call_web_view(pattern, user, self.org, url_kwargs=kwargs)
                    self.assertEqual("denied", outcome, f"{name} as {role.name.lower()}")

    @patch.dict(connection.settings_dict, {"ATOMIC_REQUESTS": False})  # stops DRF rolling back the test transaction
    def test_api_views(self):
        for name, view_class, pattern in api_views():
            # endpoints which add their own checks have to be tested by their own tests
            custom = api_custom_check(view_class)

            for method in API_METHODS:
                perm = api_permission(view_class, method)
                if not perm:
                    continue

                # anonymous users are always refused
                self.assertEqual(403, self.call_api_view(pattern, method, None), f"{method} {name} as anonymous")

                # as are users whose role doesn't have the permission, but not users whose role does
                for role, user in self.role_users.items():
                    status = self.call_api_view(pattern, method, user, self.org)
                    if not role.has_api_perm(perm):
                        self.assertEqual(403, status, f"{method} {name} as {role.name.lower()}")
                    elif not custom:
                        self.assertEqual(ALLOWED_STATUS, status, f"{method} {name} as {role.name.lower()}")
