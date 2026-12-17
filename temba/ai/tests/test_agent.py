from django.db import IntegrityError

from temba.ai.models import LLM, Agent
from temba.ai.types.openai.type import OpenAIType
from temba.tests import TembaTest
from temba.users.models import User


class AgentTest(TembaTest):
    def setUp(self):
        super().setUp()

        self.llm1 = LLM.create(self.org, self.admin, OpenAIType(), "gpt-5.4-mini", "GPT", {"api_key": "sesame"})
        self.llm2 = LLM.create(self.org, self.admin, OpenAIType(), "gpt-5.4", "GPT Big", {"api_key": "sesame"})

    def test_model(self):
        wren = Agent.create(self.org, self.admin, name="Wren", llm=self.llm1, instructions="You are Wren.")

        self.assertEqual("Wren", wren.name)
        self.assertEqual(self.llm1, wren.llm)
        self.assertEqual("You are Wren.", wren.instructions)
        self.assertEqual(self.admin, wren.created_by)
        self.assertEqual("Wren", str(wren.user))
        self.assertEqual(wren, self.llm1.agents.get())

        # its user is an agent user that can't login and isn't a member of the workspace
        self.assertTrue(wren.user.is_agent)
        self.assertTrue(wren.user.is_active)
        self.assertFalse(wren.user.has_usable_password())
        self.assertTrue(wren.user.email.startswith("agent-"))
        self.assertFalse(self.org.has_user(wren.user))
        self.assertNotIn(wren.user, self.org.get_users())

        # names are unique in a workspace, ignoring case, and a failed create doesn't leave a user behind
        with self.assertRaises(IntegrityError):
            Agent.create(self.org, self.admin, name="WREN", llm=self.llm1, instructions="")

        self.assertEqual([wren.user], list(User.objects.filter(is_agent=True)))

    def test_create_with_invalid_llm(self):
        other_llm = LLM.create(self.org2, self.admin2, OpenAIType(), "gpt-5.4-mini", "GPT", {})

        with self.assertRaises(AssertionError):
            Agent.create(self.org, self.admin, name="Wren", llm=other_llm, instructions="")

        self.llm2.soft_delete(self.admin)

        with self.assertRaises(AssertionError):
            Agent.create(self.org, self.admin, name="Wren", llm=self.llm2, instructions="")

    def test_update(self):
        wren = Agent.create(self.org, self.admin, name="Wren", llm=self.llm1, instructions="You are Wren.")

        wren.update(self.editor, name="Robin", llm=self.llm2, instructions="You are Robin.")
        wren.refresh_from_db()

        self.assertEqual("Robin", wren.name)
        self.assertEqual(self.llm2, wren.llm)
        self.assertEqual("You are Robin.", wren.instructions)
        self.assertEqual(self.editor, wren.modified_by)
        self.assertEqual("Robin", wren.user.first_name)

        self.llm1.soft_delete(self.admin)

        with self.assertRaises(AssertionError):
            wren.update(self.editor, name="Robin", llm=self.llm1, instructions="")

    def test_soft_delete(self):
        wren = Agent.create(self.org, self.admin, name="Wren", llm=self.llm1, instructions="You are Wren.")
        robin = Agent.create(self.org, self.admin, name="Robin", llm=self.llm1, instructions="You are Robin.")

        wren.soft_delete(self.editor)
        wren.refresh_from_db()

        self.assertIsNotNone(wren.deleted_on)
        self.assertTrue(wren.name.startswith("deleted-"))
        self.assertEqual(self.editor, wren.modified_by)

        # its user keeps its name but is deactivated
        self.assertEqual("Wren", wren.user.first_name)
        self.assertFalse(wren.user.is_active)

        self.assertEqual([robin], list(Agent.get_for_org(self.org)))

        # its name can be reused
        Agent.create(self.org, self.admin, name="Wren", llm=self.llm1, instructions="You are Wren again.")

    def test_llm_dependents(self):
        wren = Agent.create(self.org, self.admin, name="Wren", llm=self.llm1, instructions="")

        self.assertEqual([wren], list(self.llm1.get_dependents()["agent"]))
        self.assertEqual([], list(self.llm2.get_dependents()["agent"]))

        # an LLM can't be deleted while an agent uses it
        with self.assertRaises(AssertionError):
            self.llm1.soft_delete(self.admin)

        # but can once that agent is deleted
        wren.soft_delete(self.admin)

        self.assertEqual([], list(self.llm1.get_dependents()["agent"]))
        self.llm1.soft_delete(self.admin)

    def test_delete(self):
        wren = Agent.create(self.org, self.admin, name="Wren", llm=self.llm1, instructions="")

        wren.delete()

        self.assertFalse(Agent.objects.filter(id=wren.id).exists())

        # its user is kept, but deactivated
        wren.user.refresh_from_db()
        self.assertFalse(wren.user.is_active)

    def test_limit(self):
        with self.settings(ORG_LIMIT_DEFAULTS={"agents": 1}):
            self.assertFalse(Agent.is_limit_reached(self.org))

            Agent.create(self.org, self.admin, name="Wren", llm=self.llm1, instructions="")

            self.assertTrue(Agent.is_limit_reached(self.org))
