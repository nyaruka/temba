from django.conf import settings
from django.db import models, transaction
from django.db.models.functions import Lower
from django.utils import timezone

from temba import mailroom
from temba.orgs.models import DependencyMixin, Org
from temba.utils.models import DeletedOnMixin, OrgAsset


class LLMCredentialsError(Exception):
    pass


class LLMType:
    """
    Base type for all LLM model types
    """

    # icon to show in UI
    icon = "ai"

    # help text to show for the API key field
    api_key_help = None

    @property
    def settings(self) -> dict:
        """
        Gets the deployment level settings for this type
        """

        return settings.LLM_TYPES[self.__module__ + "." + self.__class__.__name__]

    def is_available_to(self, org, user) -> bool:
        """
        Determines whether this LLM type is available to the given user.
        """
        return True

    def get_model_choices(self, api_key: str) -> list[tuple[str, str]]:  # pragma: no cover
        """
        Validates the API key and returns the models available with it.
        """
        raise NotImplementedError()

    def get_config(self, api_key: str) -> dict:
        """
        Returns the provider-specific configuration to persist for a model.
        """
        return {"api_key": api_key}


class LLM(DeletedOnMixin, OrgAsset, DependencyMixin):
    """
    A language model that can be used for AI tasks
    """

    ROLE_TRANSLATE = "T"
    ROLE_GENERATE = "G"
    ROLE_CLASSIFY = "C"
    ROLE_NAMES = {ROLE_TRANSLATE: "translate", ROLE_GENERATE: "generate", ROLE_CLASSIFY: "classify"}
    ALL_ROLES = ROLE_TRANSLATE + ROLE_GENERATE + ROLE_CLASSIFY

    org = models.ForeignKey(Org, related_name="llms", on_delete=models.PROTECT)
    llm_type = models.CharField(max_length=16)
    model = models.CharField(max_length=64)
    max_output_tokens = models.PositiveIntegerField(default=4_096)
    config = models.JSONField()
    roles = models.CharField(max_length=3, default=ALL_ROLES)

    org_limit_key = Org.LIMIT_LLMS

    @staticmethod
    def _get_model_def(typ: LLMType, model: str) -> dict:
        models_settings = typ.settings.get("models") or {}
        assert not models_settings or model in models_settings

        model_def = models_settings.get(model, {})
        return {
            "max_output_tokens": model_def.get(
                "max_output_tokens", LLM._meta.get_field("max_output_tokens").get_default()
            ),
            "roles": model_def.get("roles", LLM.ALL_ROLES),
        }

    @classmethod
    def create(cls, org, user, typ, model: str, name: str, config: dict):
        return cls.objects.create(
            org=org,
            name=name,
            llm_type=typ.slug,
            model=model,
            config=config,
            created_by=user,
            modified_by=user,
            **cls._get_model_def(typ, model),
        )

    def update_config(self, user, typ: LLMType, model: str, name: str, config: dict):
        model_def = self._get_model_def(typ, model)

        # roles only follow the model definition when the model changes, so an edit like a rename doesn't widen them
        if typ.slug != self.llm_type or model != self.model:
            self.roles = model_def["roles"]

        self.llm_type = typ.slug
        self.model = model
        self.name = name
        self.config = config
        self.max_output_tokens = model_def["max_output_tokens"]
        self.modified_by = user
        self.save(
            update_fields=(
                "llm_type",
                "roles",
                "model",
                "name",
                "config",
                "max_output_tokens",
                "modified_by",
                "modified_on",
            )
        )

    @property
    def type(self) -> LLMType:
        return self.get_type_from_code()

    @classmethod
    def get_types(cls):
        from .types import TYPES

        return TYPES.values()

    def get_type_from_code(self):
        """
        Returns the type instance for this AI model
        """
        from .types import TYPES

        return TYPES[self.llm_type]

    def as_json(self, context=None) -> dict:
        """
        Internal API shape, consumed by the temba-llm-list component. Expects `usage_count` to have been annotated by
        annotate_usage.
        """

        return {
            "uuid": str(self.uuid),
            "name": self.name,
            "type": self.llm_type,
            "icon": self.type.icon,
            "model": self.model,
            "usages": self.usage_count,
        }

    def get_dependents(self):
        dependents = super().get_dependents()
        dependents["agent"] = self.agents.filter(deleted_on=None)
        return dependents

    def translate(self, source: str, target: str, items: dict[str, list[str]]) -> dict[str, list[str]]:
        return mailroom.get_client().llm_translate(self, source, target, items)

    def soft_delete(self, user):
        assert not (self.is_system and not self.org.deleted_on), "can't delete system LLMs"

        super().soft_delete(user)

        self.deleted_on = timezone.now()
        self.name = self._deleted_name()
        self.modified_by = user
        self.save(update_fields=("name", "deleted_on", "modified_by", "modified_on"))

    class Meta:
        constraints = [models.UniqueConstraint("org", Lower("name"), name="unique_llm_names")]


class Agent(DeletedOnMixin, OrgAsset):
    """
    An AI agent that can converse with contacts using one of the workspace's LLMs. Each agent has its own user, which
    isn't a member of the workspace and can't log in, so that everything the agent does can be credited to it.
    """

    org = models.ForeignKey(Org, related_name="agents", on_delete=models.PROTECT)
    llm = models.ForeignKey(LLM, related_name="agents", on_delete=models.PROTECT)
    instructions = models.TextField()
    user = models.OneToOneField(settings.AUTH_USER_MODEL, related_name="agent", on_delete=models.PROTECT)

    org_limit_key = Org.LIMIT_AGENTS

    @classmethod
    def create(cls, org, user, *, name: str, llm: LLM, instructions: str):
        assert llm.org == org and not llm.deleted_on, "LLM must be an active LLM of the same workspace"

        from temba.users.models import User

        # so a failed insert, e.g. on a taken name, doesn't leave the agent's user behind
        with transaction.atomic():
            return cls.objects.create(
                org=org,
                name=name,
                llm=llm,
                instructions=instructions,
                user=User.objects.create_agent_user(name),
                created_by=user,
                modified_by=user,
            )

    def update(self, user, *, name: str, llm: LLM, instructions: str):
        assert llm.org_id == self.org_id and not llm.deleted_on, "LLM must be an active LLM of the same workspace"

        self.name = name
        self.llm = llm
        self.instructions = instructions
        self.modified_by = user
        self.save(update_fields=("name", "llm", "instructions", "modified_by", "modified_on"))

        # the agent's user carries its name so that what it does is credited to it by name
        self.user.first_name = name
        self.user.save(update_fields=("first_name",))

    def soft_delete(self, user):
        self.deleted_on = timezone.now()
        self.name = self._deleted_name()
        self.modified_by = user
        self.save(update_fields=("name", "deleted_on", "modified_by", "modified_on"))

        # its user keeps the agent's name, as that's what things it did are credited to, but can no longer act
        self.user.is_active = False
        self.user.save(update_fields=("is_active",))

    def delete(self):
        """
        Deletes this agent as part of deleting its workspace. Its user is kept, deactivated, like the workspace's other
        users.
        """
        self.user.is_active = False
        self.user.save(update_fields=("is_active",))

        super().delete()

    class Meta:
        constraints = [models.UniqueConstraint("org", Lower("name"), name="unique_agent_names")]
