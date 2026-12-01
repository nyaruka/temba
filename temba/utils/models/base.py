import copy
import types
from enum import Enum

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from temba.utils.fields import NameValidator
from temba.utils.uuid import is_uuid, uuid4


def field_values(obj) -> dict:
    """
    Snapshots the concrete field values of the given instance so that changes to it can be found later
    """
    return {f.attname: copy.deepcopy(getattr(obj, f.attname)) for f in obj._meta.concrete_fields if not f.primary_key}


def changed_fields(obj, before: dict) -> list[str]:
    """
    Gets the names of the fields of the given instance which differ from the given snapshot
    """
    return [
        f.name
        for f in obj._meta.concrete_fields
        if f.attname in before and getattr(obj, f.attname) != before[f.attname]
    ]


def generate_uuid():
    """
    Returns a random stringified UUID for use with older models that use char fields instead of UUID fields
    """
    return str(uuid4())


def patch_queryset_count(qs, function):
    """
    As of Django 2.2 a patched .count on querysets has to look like a real method
    """
    qs.count = types.MethodType(lambda s: function(), qs)


def delete_in_batches(qs, *, batch_size: int = 1000, pk: str = "id", pre_delete=None, post_delete=None) -> int:
    """
    Deletes objects from the given queryset in batches returning the number deleted. Callback functions can be provided
    as `pre_delete` and `post_delete` which will be called pre and post batch deletion respectively. If `post_delete`
    returns falsey then batch processing stops.
    """

    num_deleted = 0

    while True:
        pk_batch = list(qs.values_list(pk, flat=True)[:batch_size])
        if not pk_batch:
            break

        if pre_delete:
            pre_delete(pk_batch)

        qs.model.objects.filter(**{f"{pk}__in": pk_batch}).delete()
        num_deleted += len(pk_batch)

        if post_delete and not post_delete():
            break

    return num_deleted


def update_if_changed(obj, **kwargs) -> bool:
    """
    Updates the given model instance with the given values, saving it if a change was made.
    """
    update_fields = []
    for attr, value in kwargs.items():
        if getattr(obj, attr) != value:
            setattr(obj, attr, value)
            update_fields.append(attr)

    if update_fields:
        obj.save(update_fields=update_fields)

    return bool(update_fields)


class LegacyIDMixin(models.Model):
    """
    Model mixin for things which still have a 32 bit int primary key which should eventually be converted to bigint
    """

    id = models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")

    class Meta:
        abstract = True


class LegacyUUIDMixin(models.Model):
    """
    Model mixin for things with an old-style VARCHAR(36) UUID
    """

    uuid = models.CharField(
        max_length=36,
        unique=True,
        db_index=True,
        default=generate_uuid,
        verbose_name=_("Unique Identifier"),
        help_text=_("The unique identifier for this object"),
    )

    class Meta:
        abstract = True


class CreatedByMixin(models.Model):
    """
    Model mixin for things which record who created them and when
    """

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_on = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        abstract = True


class ModifiedByMixin(models.Model):
    """
    Model mixin for things which record who last modified them and when
    """

    modified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    modified_on = models.DateTimeField(default=timezone.now, editable=False)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")

        if update_fields is None or "modified_on" in update_fields:
            self.modified_on = timezone.now()

        return super().save(*args, **kwargs)

    class Meta:
        abstract = True


class LegacyIsActiveMixin(models.Model):
    """
    Model mixin for things which are soft deleted by setting `is_active` to false. Being replaced by `DeletedOnMixin`
    model by model, so the models still using this are the ones left to convert.
    """

    is_active = models.BooleanField(default=True)

    class Meta:
        abstract = True


class DeletedOnMixin(models.Model):
    """
    Model mixin for things which are soft deleted by setting `deleted_on`, replacing `LegacyIsActiveMixin`. A model
    moves over in two releases, each safe against the code of the release before it:

     1. add `deleted_on` backfilled from `is_active`, switch from `LegacyIsActiveMixin` to this mixin, and give the
        `is_active` column a database default so the previous release can still insert rows
     2. backfill anything the previous release soft deleted while the first was deploying, and drop the column

    Big tables, or ones other services read, need the first step split so `deleted_on` is written alongside `is_active`
    and backfilled before anything reads it.
    """

    deleted_on = models.DateTimeField(null=True)

    class Meta:
        abstract = True


def exclude_deleted(qs):
    """
    Excludes soft deleted objects from the given queryset if its model can be soft deleted
    """
    if issubclass(qs.model, DeletedOnMixin):
        return qs.filter(deleted_on=None)
    if issubclass(qs.model, LegacyIsActiveMixin):
        return qs.filter(is_active=True)
    return qs


class UUIDMixin(models.Model):
    """
    Model mixin for things with a UUID
    """

    uuid = models.UUIDField(unique=True, default=uuid4)

    class Meta:
        abstract = True


class NameMixin(models.Model):
    """
    Model mixin for things with a name
    """

    MAX_NAME_LEN = 64
    RESERVED_NAMES = set()  # lowercase names users can't use, e.g. as they'd be confused with system ones

    name = models.CharField(max_length=MAX_NAME_LEN, validators=[NameValidator(MAX_NAME_LEN)])

    @classmethod
    def get_unique_name(cls, org, base_name: str, ignore=None) -> str:
        """
        Generates a unique name from the given base name that won't conflict with any named object in the given queryset
        """
        qs = cls.get_for_org(org)
        if ignore:
            qs = qs.exclude(id=ignore.id)

        def is_reserved(name: str) -> bool:
            # the ignored object can keep a reserved name it already has
            return cls.is_reserved_name(name) and not (ignore and ignore.name.lower() == name.lower())

        count = 1
        while True:
            count_str = f" {count}"
            name = f"{base_name[: cls.MAX_NAME_LEN - len(count_str)]}{count_str}" if count > 1 else base_name
            if not is_reserved(name) and not qs.filter(name__iexact=name).exists():
                return name
            count += 1

    @classmethod
    def is_reserved_name(cls, value: str) -> bool:
        return value.lower() in cls.RESERVED_NAMES

    @classmethod
    def is_valid_name(cls, value: str) -> bool:
        try:
            NameValidator(max_length=cls.MAX_NAME_LEN)(value)
            return not cls.is_reserved_name(value)
        except ValidationError:
            return False

    @classmethod
    def clean_name(cls, original: str) -> str:
        """
        Cleans a name from an import to try to make it valid
        """
        return original.strip()[: cls.MAX_NAME_LEN].strip().replace('"', "'").replace("\\", "/").replace("\0", "")

    def _deleted_name(self) -> str:
        return f"deleted-{uuid4()}-{self.name}"[: self.MAX_NAME_LEN]

    class Meta:
        abstract = True


class OrgLimitMixin:
    """
    Mixin for things which are limited per org. Deliberately not a model mixin - it adds no fields of its own, so it
    can be mixed into models which don't have the rest of the `OrgAsset` machinery (e.g. things without a name).
    """

    org_limit_key = None

    @classmethod
    def get_countable_for_org(cls, org):
        """
        The objects which count against this org's limit. Override to narrow it further.
        """
        return exclude_deleted(cls._default_manager.filter(org=org))

    @classmethod
    def is_limit_reached(cls, org) -> bool:
        """
        Returns whether we've reached the org limit for this model
        """

        if cls.org_limit_key:
            return cls.get_countable_for_org(org).count() >= org.get_limit(cls.org_limit_key)

        return False


class OrgAsset(UUIDMixin, NameMixin, CreatedByMixin, ModifiedByMixin, OrgLimitMixin):
    """
    Base for the named things users manage in a workspace, such as flows, groups and channels, most of which can be
    referenced by UUID and name (e.g. from flow definitions and exports)
    """

    class ImportResult(Enum):
        MATCHED = 1  # import matches an existing object
        UPDATED = 2  # import matches an existing object which was updated
        CREATED = 3  # import created a new object
        IGNORED_INVALID = 4  # import ignored because it's invalid
        IGNORED_LIMIT_REACHED = 5  # import ignored because workspace has reached limit

    is_system = models.BooleanField(default=False)  # not user created, doesn't count against limits

    @classmethod
    def get_for_org(cls, org):
        return exclude_deleted(cls._default_manager.filter(org=org))

    @classmethod
    def get_countable_for_org(cls, org):
        return cls.get_for_org(org).filter(is_system=False)  # system objects don't count against limits

    @classmethod
    def import_def(cls, org, user, definition: dict, preview: bool = False) -> tuple:
        """
        Imports an exported definition returning the new or matching object and the import result.
        """
        is_valid = cls.clean_import_def(definition)

        # an invalid definition can still match against an existing object
        match = cls.get_import_match(org, definition)

        if match:
            if match.is_system:  # we never update system objects
                return match, cls.ImportResult.MATCHED

            updates = cls.get_import_match_updates(match, definition)

            if not preview and updates:
                for attr, value in updates.items():
                    setattr(match, attr, value)
                match.save(update_fields=updates.keys())

            return match, cls.ImportResult.UPDATED if len(updates) > 0 else cls.ImportResult.MATCHED

        if not is_valid:
            return None, cls.ImportResult.IGNORED_INVALID

        if cls.is_limit_reached(org):
            return None, cls.ImportResult.IGNORED_LIMIT_REACHED

        if preview:
            return None, cls.ImportResult.CREATED

        return cls.create_from_import_def(org, user, definition), cls.ImportResult.CREATED

    @classmethod
    def clean_import_def(cls, definition: dict) -> bool:
        """
        Cleans an import definition and returns whether it was made valid or not.
        """
        definition["uuid"] = definition["uuid"] if is_uuid(definition.get("uuid", "")) else None
        definition["name"] = cls.clean_name(definition.get("name", ""))

        return bool(definition["name"])  # if we have a name we are valid

    @classmethod
    def get_import_match(cls, org, definition: dict):
        """
        Gets the existing object (if any) that matches the import definition.
        """
        if definition["uuid"]:
            existing = cls.get_for_org(org).filter(uuid=definition["uuid"]).first()
            if existing:
                return existing

        if definition["name"]:
            return cls.get_for_org(org).filter(name__iexact=definition["name"]).first()

        return None

    @classmethod
    def get_import_match_updates(cls, match, definition: dict) -> dict:
        """
        Gets the field updates we need to make to the existing matching object that matches the import definition.
        """
        updates = {}
        if definition["name"] and definition["name"] != match.name:
            updates = {"name": cls.get_unique_name(match.org, definition["name"], ignore=match)}
        return updates

    @classmethod
    def create_from_import_def(cls, org, user, definition: dict):  # pragma: no cover
        raise NotImplementedError("importable classes must define this")

    def as_export_ref(self) -> dict:
        return {"uuid": str(self.uuid), "name": self.name}

    def __str__(self):
        """
        How widgets will render this object
        """
        return self.name

    def __repr__(self):
        """
        How the shell will render this object
        """
        return f'<{self.__class__.__name__}: id={self.id} name="{self.name}">'

    class Meta:
        abstract = True
