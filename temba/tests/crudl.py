from abc import abstractmethod
from http.cookies import SimpleCookie

from django.conf import settings
from django.db.models import QuerySet
from django.forms import model_to_dict
from django.http import Http404
from django.test import RequestFactory
from django.urls import resolve, reverse
from django.utils import timezone

from temba.users.models import User
from temba.utils.models import exclude_deleted


class CRUDLTestMixin:
    def requestView(self, url, user, *, post_data=None, checks=(), choose_org=None, **kwargs):
        """
        Requests the given URL as a specific user and runs a set of checks
        """

        method = "POST" if post_data is not None else "GET"
        user_name = user.email if user else "anonymous"
        msg_prefix = f"{method} {url} as {user_name}"
        pre_msg_prefix = f"before {msg_prefix}"

        if user and self._reuse_login(user, choose_org):
            # as good as a fresh login, which logging out and in again for every request would only repeat
            session_cookie = self.client.cookies[settings.SESSION_COOKIE_NAME]
            self.client.cookies = SimpleCookie()
            self.client.cookies[settings.SESSION_COOKIE_NAME] = session_cookie.value
        else:
            self.client.logout()

            if user:
                self.login(user, choose_org=choose_org)
                self._last_login = (user, choose_org, self.client.session.session_key, dict(self.client.session))

        for check in checks:
            check.pre_check(self, pre_msg_prefix)

        response = self.client.post(url, post_data, **kwargs) if method == "POST" else self.client.get(url, **kwargs)

        for check in checks:
            check.check(self, response, msg_prefix)

        return response

    def _reuse_login(self, user, choose_org) -> bool:
        """
        Whether the last login made by requestView is still in place exactly as it was made, i.e. as the same user
        with the same org and nothing since having changed the session
        """
        last = getattr(self, "_last_login", None)
        if not last or last[0] != user or last[1] != choose_org or not user.is_active:
            return False

        # e.g. a password change since, which ends the user's sessions
        if last[3].get("_auth_user_hash") != user.get_session_auth_hash():
            return False

        cookie = self.client.cookies.get(settings.SESSION_COOKIE_NAME)
        if not cookie or cookie.value != last[2] or dict(self.client.session) != last[3]:
            return False

        # the org a fresh login would choose now, which a change to the user's orgs since can have changed
        org = choose_org or user.orgs.filter(deleted_on=None).order_by("-created_on").first()
        return last[3].get("org_id") == (org.id if org else None)

    def process_wizard(self, view_name, url, form_data):
        response = None
        for step, data in form_data.items():
            if not data:
                break

            # prepends each field name with the step name
            data = {f"{step}-{key}": value for key, value in data.items()}
            response = self.client.post(url, {f"{view_name}-current_step": step, **data})
            if response.status_code == 200 and "form" in response.context and response.context["form"].errors:
                return response

            if response.status_code == 302:
                return response
        return response

    def assertRequestDisallowed(self, url, users: list):
        """
        Asserts that the given users cannot fetch the given URL
        """

        for user in users:
            self.requestView(url, user, checks=[LoginRedirectOr404()])

    def assertReadFetch(self, url, users: list, *, context_object=None, status=200, choose_org=None):
        """
        Asserts that the given users can fetch the given read page
        """

        checks = [StatusCode(status)]
        if context_object:
            checks.append(ContextObject(context_object))

        response = None
        for user in users:
            response = self.requestView(url, user, checks=checks, choose_org=choose_org)

        return response

    def assertListFetch(
        self, url, users, *, context_objects=None, context_object_count=None, status=200, choose_org=None
    ):
        checks = [StatusCode(status)]
        if context_objects is not None:
            checks.append(ContextObjectList(context_objects))
        elif context_object_count is not None:
            checks.append(ContextObjectCount(context_object_count))

        response = None
        for user in users:
            response = self.requestView(url, user, checks=checks, choose_org=choose_org)

        return response

    def assertCreateFetch(self, url, users, *, form_fields=(), status=200, choose_org=None):
        checks = [StatusCode(status), FormFields(form_fields)]
        if isinstance(form_fields, dict):
            checks.append(FormInitialValues(form_fields))

        response = None
        for user in users:
            response = self.requestView(url, user, checks=checks, choose_org=choose_org)

        return response

    def assertCreateSubmit(self, url, user, data, *, form_errors=None, new_obj_query=None, success_status=302):
        assert form_errors or new_obj_query is not None, "must specify form_errors or new_obj_query"

        if form_errors:
            checks = [StatusCode(200), FormErrors(form_errors)]
            if new_obj_query:
                checks.append(ObjectNotCreated(new_obj_query))
        else:
            checks = [StatusCode(success_status), NoFormErrors(), ObjectCreated(new_obj_query, user)]

        return self.requestView(url, user, post_data=data, checks=checks, choose_org=self.org)

    def assertUpdateFetch(self, url, users, *, form_fields=(), status=200, choose_org=None):
        checks = [StatusCode(status), FormFields(form_fields)]
        if isinstance(form_fields, dict):
            checks.append(FormInitialValues(form_fields))

        response = None
        for user in users:
            response = self.requestView(url, user, checks=checks, choose_org=choose_org)

        return response

    def assertUpdateSubmit(self, url, user, data, *, form_errors=None, object_unchanged=None, success_status=302):
        assert not form_errors or object_unchanged, "if form_errors specified, must also specify object_unchanged"

        if form_errors:
            checks = [StatusCode(200), FormErrors(form_errors), ObjectUnchanged(object_unchanged)]
        else:
            checks = [StatusCode(success_status), NoFormErrors(), ObjectModified(url, user, self.org)]

        return self.requestView(url, user, post_data=data, checks=checks, choose_org=self.org)

    def assertDeleteFetch(self, url, users, *, status=200, as_modal=False, choose_org=None):
        checks = [StatusCode(status)]
        kwargs = {"HTTP_X_PJAX": True} if as_modal else {}

        response = None
        for user in users:
            response = self.requestView(url, user, checks=checks, choose_org=choose_org, **kwargs)

        return response

    def assertDeleteSubmit(
        self, url, user, *, object_unchanged=None, object_deleted=None, object_deactivated=None, success_status=302
    ):
        assert object_unchanged or object_deleted or object_deactivated, (
            "must specify object_unchanged or object_deleted or object_deactivated"
        )

        if object_unchanged:
            checks = [ObjectUnchanged(object_unchanged)]
        elif object_deleted:
            checks = [StatusCode(success_status), ObjectDeleted(object_deleted)]
        else:
            checks = [StatusCode(success_status), ObjectDeactivated(object_deactivated, user)]

        return self.requestView(url, user, post_data={}, checks=checks)

    def assertStaffOnly(self, url: str, choose_org=None):
        self.requestView(url, None, checks=[LoginRedirect()], choose_org=choose_org)
        self.requestView(url, self.operator, checks=[LoginRedirect()], choose_org=choose_org)
        self.requestView(url, self.editor, checks=[LoginRedirect()], choose_org=choose_org)
        self.requestView(url, self.admin, checks=[LoginRedirect()], choose_org=choose_org)

        return self.requestView(url, self.customer_support, checks=[StatusCode(200)], choose_org=choose_org)

    def assertPageMenu(self, url, user, items: list, *, choose_org=None):
        response = self.requestView(
            url, user, checks=[StatusCode(200), ContentType("application/json")], choose_org=choose_org
        )

        def matcher(i):
            m = i["name"]
            if "count" in i:
                m = f"{m} ({i['count']})"
            if "items" in i:
                m = (m, [matcher(c) for c in i["items"] if "name" in c])
            return m

        actual = []
        for item in response.json()["results"]:
            if "name" in item:
                actual.append(matcher(item))

        self.assertEqual(items, actual)

    def assertContentMenu(self, url: str, user, items: list, choose_org=None):
        response = self.requestView(
            url,
            user,
            checks=[StatusCode(200), ContentType("application/json")],
            choose_org=choose_org,
            HTTP_X_TEMBA_CONTENT_MENU=1,
            HTTP_X_TEMBA_SPA=1,
        )
        self.assertEqual(items, [item.get("label", "-") for item in response.json()["items"]])

    def assertBulkActions(self, response, keys: list):
        """
        Asserts the bulk action keys a list page offers its list component, in order
        """
        self.assertEqual(keys, [a["key"] for a in response.context["list_bulk_actions"]])


class BaseCheck:
    def pre_check(self, test_cls, desc):
        pass

    @abstractmethod
    def check(self, test_cls, response, desc):
        pass

    @staticmethod
    def get_context_item(test_cls, response, key, msg_prefix):
        test_cls.assertIn(key, response.context, msg=f"{msg_prefix}: expected {key} in context")
        return response.context[key]


class ContextObject(BaseCheck):
    def __init__(self, obj):
        self.object = obj

    def check(self, test_cls, response, msg_prefix):
        obj = self.get_context_item(test_cls, response, "object", msg_prefix)
        test_cls.assertEqual(self.object, obj, msg=f"{msg_prefix}: object mismatch")


class ContextObjectList(BaseCheck):
    def __init__(self, objects):
        self.objects = objects

    def check(self, test_cls, response, msg_prefix):
        object_list = self.get_context_item(test_cls, response, "object_list", msg_prefix)
        test_cls.assertEqual(list(self.objects), list(object_list), msg=f"{msg_prefix}: object list mismatch")


class ContextObjectCount(BaseCheck):
    def __init__(self, count):
        self.count = count

    def check(self, test_cls, response, msg_prefix):
        object_list = self.get_context_item(test_cls, response, "object_list", msg_prefix)
        test_cls.assertEqual(self.count, len(object_list), msg=f"{msg_prefix}: object count mismatch")


def reset_modified_by(obj):
    """
    Sets who last modified the given object to the system user, so that a check can tell whether a view set it
    """
    if hasattr(obj, "modified_by_id"):
        type(obj)._default_manager.filter(pk=obj.pk).update(modified_by=User.get_system_user())


def check_modified(test_cls, obj, user, since, msg_prefix):
    """
    Checks the given object, if it records who last modified it, was modified by the given user since the given time
    """
    if hasattr(obj, "modified_by_id"):
        test_cls.assertEqual(user, obj.modified_by, msg=f"{msg_prefix}: modified_by mismatch")
        if since:
            test_cls.assertGreaterEqual(obj.modified_on, since, msg=f"{msg_prefix}: expected modified_on to change")


class ObjectCreated(BaseCheck):
    def __init__(self, query, user=None):
        self.query = query
        self.user = user

    def pre_check(self, test_cls, msg_prefix):
        created = self.query.exists()
        sql = str(self.query.query)
        test_cls.assertFalse(created, msg=f"{msg_prefix}: expected no existing object to match: {sql}")

    def check(self, test_cls, response, msg_prefix):
        count = self.query.count()
        sql = str(self.query.query)
        test_cls.assertEqual(1, count, msg=f"{msg_prefix}: expected object to be created matching: {sql}")

        if self.user:
            obj = self.query.get()
            if hasattr(obj, "created_by_id"):
                test_cls.assertEqual(self.user, obj.created_by, msg=f"{msg_prefix}: created_by mismatch")
            check_modified(test_cls, obj, self.user, None, msg_prefix)


class ObjectNotCreated(BaseCheck):
    def __init__(self, query):
        self.query = query

    def check(self, test_cls, response, msg_prefix):
        count = self.query.count()
        sql = str(self.query.query)
        test_cls.assertEqual(0, count, msg=f"{msg_prefix}: expected no object to be created matching: {sql}")


class ObjectUnchanged(BaseCheck):
    def __init__(self, obj):
        self.obj = obj
        self.obj_state = self.obj_as_dict(obj)

    def check(self, test_cls, response, msg_prefix):
        self.obj.refresh_from_db()

        test_cls.assertEqual(self.obj_state, self.obj_as_dict(self.obj), msg=f"{msg_prefix}: object state changed")

    def obj_as_dict(self, obj) -> dict:
        d = model_to_dict(obj)
        for k, v in d.items():
            # don't consider list ordering as significant
            if isinstance(v, list):
                d[k] = list(sorted(v, key=lambda x: str(x)))

        # ignore some User fields which are modified by logging in or can't be compared
        if isinstance(obj, User):
            del d["last_login"]
            del d["session_key"]
            del d["avatar"]

        return d


class ObjectDeleted(BaseCheck):
    def __init__(self, obj):
        self.obj = obj

    def check(self, test_cls, response, msg_prefix):
        try:
            self.obj.refresh_from_db()
        except Exception:
            return

        test_cls.fail(msg=f"{msg_prefix}: object not deleted")


class ObjectDeactivated(BaseCheck):
    def __init__(self, obj, user=None):
        self.obj = obj
        self.user = user

    def pre_check(self, test_cls, msg_prefix):
        if self.user:
            reset_modified_by(self.obj)
        self.started = timezone.now()

    def check(self, test_cls, response, msg_prefix):
        self.obj.refresh_from_db()
        model = type(self.obj)
        is_live = exclude_deleted(model.objects.filter(pk=self.obj.pk)).exists()
        test_cls.assertFalse(is_live, msg=f"{msg_prefix}: expected object to be soft deleted")

        if self.user:
            check_modified(test_cls, self.obj, self.user, self.started, msg_prefix)


class ObjectModified(BaseCheck):
    """
    Checks that the object an update view acts on was modified by the given user
    """

    def __init__(self, url, user, org):
        self.url = url
        self.user = user
        self.org = org

    @staticmethod
    def get_object(request):
        # ask the view which object it acts on, as many look it up from the request rather than the URL
        match = resolve(request.path)
        view_class = getattr(match.func, "view_class", None)
        if not hasattr(view_class, "get_object"):
            return None

        view = view_class()
        view.setup(request, *match.args, **match.kwargs)
        try:
            return view.get_object()
        except Http404 as e:
            # the update may have taken the object out of the view's queryset
            model = getattr(view_class, "model", None)
            if model:
                try:
                    return view.get_object(queryset=model._default_manager.all())
                except Http404:
                    pass

            raise Http404(f"{view_class.__qualname__} couldn't find its object for {request.path}") from e

    def pre_check(self, test_cls, msg_prefix):
        request = RequestFactory().get(self.url)
        request.user = self.user
        request.org = self.org

        reset_modified_by(self.get_object(request))
        self.started = timezone.now()

    def check(self, test_cls, response, msg_prefix):
        obj = self.get_object(response.wsgi_request)
        if obj:
            check_modified(test_cls, obj, self.user, self.started, msg_prefix)


class FormFields(BaseCheck):
    def __init__(self, fields):
        self.fields = fields

    def check(self, test_cls, response, msg_prefix):
        form = self.get_context_item(test_cls, response, "form", msg_prefix)
        fields = list(form.fields.keys())
        if "loc" in fields:
            fields.remove("loc")

        test_cls.assertEqual(list(self.fields), list(fields), msg=f"{msg_prefix}: form fields mismatch")


class FormInitialValues(BaseCheck):
    def __init__(self, fields: dict):
        self.fields = fields

    def check(self, test_cls, response, msg_prefix):
        form = self.get_context_item(test_cls, response, "form", msg_prefix)
        for field_key, value in self.fields.items():
            actual = form.initial[field_key] if field_key in form.initial else form.fields[field_key].initial
            if isinstance(actual, QuerySet):
                actual = list(actual)

            test_cls.assertEqual(
                actual,
                value,
                msg=f"{msg_prefix}: form field '{field_key}' initial value mismatch",
            )


class FormErrors(BaseCheck):
    def __init__(self, form_errors):
        self.form_errors = form_errors

    def check(self, test_cls, response, msg_prefix):
        actual = {}
        for field_key, errors in response.context["form"].errors.items():
            actual[field_key] = errors[0] if len(errors) == 1 else errors

        test_cls.assertEqual(actual, self.form_errors, msg=f"{msg_prefix}: form errors mismatch")


class NoFormErrors(BaseCheck):
    def check(self, test_cls, response, msg_prefix):
        test_cls.assertNoFormErrors(response)


class LoginRedirect(BaseCheck):
    """
    Anonymous users should be redirected to login, authenticated users without permission should get a 403.
    """

    def check(self, test_cls, response, msg_prefix):
        if response.wsgi_request.user.is_authenticated:
            test_cls.assertPermissionDenied(response, msg=f"{msg_prefix}: expected permission denied")
        else:
            test_cls.assertLoginRedirect(response, msg=f"{msg_prefix}: expected login redirect")


class StatusCode(BaseCheck):
    def __init__(self, status: int):
        self.status = status

    def check(self, test_cls, response, msg_prefix):
        test_cls.assertEqual(self.status, response.status_code, msg=f"{msg_prefix}: status code mismatch")


class ContentType(BaseCheck):
    def __init__(self, content_type: str):
        self.content_type = content_type

    def check(self, test_cls, response, msg_prefix):
        test_cls.assertEqual(
            self.content_type, response.headers["content-type"], msg=f"{msg_prefix}: content type mismatch"
        )


class StaffRedirect(BaseCheck):
    def check(self, test_cls, response, msg_prefix):
        test_cls.assertRedirect(response, reverse("staff.org_service"), msg=f"{msg_prefix}: expected staff redirect")


class LoginRedirectOr404(BaseCheck):
    """
    Anonymous users should be redirected to login, authenticated users without permission should get a 403, and either
    can get a 404 if the object doesn't exist in their org.
    """

    def check(self, test_cls, response, msg_prefix):
        if response.wsgi_request.user.is_authenticated:
            if response.status_code == 403:
                test_cls.assertPermissionDenied(response, msg=f"{msg_prefix}: expected permission denied")
            else:
                test_cls.assertEqual(404, response.status_code, msg=f"{msg_prefix}: expected 403 or 404")
        elif response.status_code == 302:
            test_cls.assertLoginRedirect(response, msg=f"{msg_prefix}: expected login redirect")
        else:
            test_cls.assertEqual(404, response.status_code, msg=f"{msg_prefix}: expected login redirect or 404")
