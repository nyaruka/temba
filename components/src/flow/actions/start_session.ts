import { msg } from '@lit/localize';
import {
  localizedOption,
  renderMixedList,
  renderFlowLinks,
  renderHighlightedText,
  validateRecipients
} from '../utils';
import { html } from 'lit-html';
import {
  ActionConfig,
  ACTION_GROUPS,
  FormData,
  ValidationResult,
  FlowTypes
} from '../types';
import { Node, StartSession } from '../../store/flow-definition';
import { Icon } from '../../Icons';
import { CustomEventType } from '../../interfaces';

const START_TYPE_OPTIONS = [
  localizedOption('manual', () => msg('Select recipients manually')),
  localizedOption('query', () => msg('Select a contact with a query')),
  localizedOption('create', () => msg('Create a new contact'))
];

export const start_session: ActionConfig = {
  get name() {
    return msg('Start Flow');
  },
  get subtitle() {
    return msg('Kick off a flow for other contacts, separate from this one.');
  },
  group: ACTION_GROUPS.broadcast,
  flowTypes: [FlowTypes.VOICE, FlowTypes.MESSAGE, FlowTypes.BACKGROUND],
  render: (_node: Node, action: StartSession) => {
    let recipientsDisplay = html``;
    if (action.create_contact) {
      recipientsDisplay = html`${msg('Create a new contact')}`;
    } else if ((action as any).contact_query) {
      recipientsDisplay = html`${renderHighlightedText(
        (action as any).contact_query,
        true
      )}`;
    } else {
      const recipients = [
        ...(action.groups || []).map((g) => ({
          name: g.name,
          icon: Icon.group,
          uuid: g.uuid,
          eventType: CustomEventType.GroupClicked
        })),
        ...(action.contacts || []).map((c) => ({
          name: c.name,
          icon: Icon.contacts,
          uuid: c.uuid,
          eventType: CustomEventType.ContactClicked
        })),
        ...(action.legacy_vars || []).map((v) => ({
          name: v,
          icon: Icon.contacts,
          content: renderHighlightedText(v, true)
        }))
      ];
      recipientsDisplay = html`${renderMixedList(recipients)}`;
    }

    return html`
      <div>
        <div>${recipientsDisplay}</div>
        <div style="margin-top: 0.5em">
          ${renderFlowLinks([action.flow], 'flow')}
        </div>
      </div>
    `;
  },

  toFormData: (action: StartSession) => {
    const extendedAction = action as StartSession & {
      contact_query?: string;
      exclusions?: { in_a_flow?: boolean };
    };

    // Determine start type based on action properties
    let startTypeValue = 'manual';
    if (action.create_contact) {
      startTypeValue = 'create';
    } else if (extendedAction.contact_query) {
      startTypeValue = 'query';
    }

    // Map value to full option object for proper display
    const startType =
      START_TYPE_OPTIONS.find((opt) => opt.value === startTypeValue) ||
      START_TYPE_OPTIONS[0];

    return {
      flow: action.flow ? [action.flow] : null,
      recipients: [
        ...(action.contacts || []).map((c) => ({
          id: c.uuid,
          name: c.name,
          type: 'contact'
        })),
        ...(action.groups || []).map((g) => ({
          id: g.uuid,
          name: g.name,
          type: 'group'
        })),
        ...(action.legacy_vars || []).map((v) => ({
          id: v,
          name: v,
          type: 'expression'
        }))
      ],
      startType: [startType],
      contactQuery: extendedAction.contact_query || '',
      skipContactsInFlow: extendedAction.exclusions?.in_a_flow || false,
      uuid: action.uuid
    };
  },

  form: {
    flow: {
      type: 'select',
      get label() {
        return msg('Flow');
      },
      required: true,
      searchable: true,
      endpoint: '/api/v2/flows.json?archived=false',
      valueKey: 'uuid',
      nameKey: 'name'
    },
    startType: {
      type: 'select',
      get label() {
        return msg('Start Type');
      },
      required: true,
      options: START_TYPE_OPTIONS
    },
    recipients: {
      type: 'select',
      get label() {
        return msg('Recipients');
      },
      multi: true,
      searchable: true,
      endpoint: '/contact/omnibox/?types=gc',
      queryParam: 'search',
      valueKey: 'id',
      nameKey: 'name',
      expressions: 'session',
      get helpText() {
        return msg('At most 100 contacts are started.');
      },
      conditions: {
        visible: (formData: FormData) => {
          const startType = formData.startType?.[0]?.value;
          return startType === 'manual';
        }
      }
    },
    contactQuery: {
      type: 'text',
      evaluated: true,
      get label() {
        return msg('Contact Query');
      },
      get helpText() {
        return msg('Only one matching contact is started.');
      },
      maxLength: 10000,
      get placeholder() {
        return msg('e.g. household_id = @fields.household_id');
      },
      conditions: {
        visible: (formData: FormData) => {
          const startType = formData.startType?.[0]?.value;
          return startType === 'query';
        }
      }
    },
    skipContactsInFlow: {
      type: 'checkbox',
      get label() {
        return msg('Skip contacts currently in a flow');
      },
      get helpText() {
        return msg('Prevents interrupting contacts who are already in a flow.');
      }
    }
  },

  layout: [
    'flow',
    'startType',
    'recipients',
    'contactQuery',
    'skipContactsInFlow'
  ],

  validate: (formData: FormData): ValidationResult => {
    const errors: { [key: string]: string } = {};

    const startType = formData.startType?.[0]?.value;

    // Check if manual selection has recipients
    if (
      startType === 'manual' &&
      (!formData.recipients || formData.recipients.length === 0)
    ) {
      errors.recipients = msg('At least one contact or group must be selected');
    }

    if (startType === 'manual') {
      const recipientsError = validateRecipients(formData.recipients || []);
      if (recipientsError) {
        errors.recipients = recipientsError;
      }
    }

    // Check if query has a query string
    if (
      startType === 'query' &&
      (!formData.contactQuery || !formData.contactQuery.trim())
    ) {
      errors.contactQuery = msg('Contact query is required');
    }

    return {
      valid: Object.keys(errors).length === 0,
      errors
    };
  },

  fromFormData: (formData: FormData): StartSession => {
    const action: StartSession & {
      contact_query?: string;
      exclusions?: { in_a_flow: boolean };
    } = {
      uuid: formData.uuid,
      type: 'start_session',
      flow: {
        uuid: formData.flow[0].uuid || formData.flow[0].value,
        name: formData.flow[0].name
      },
      groups: [],
      contacts: []
    };

    // Get the start type value from array
    const startTypeValue = formData.startType[0].value;

    // Handle different start types
    if (startTypeValue === 'create') {
      action.create_contact = true;
    } else if (startTypeValue === 'query') {
      action.contact_query = formData.contactQuery || '';
    } else {
      // Manual selection - separate contacts, groups, and legacy vars
      const recipients = formData.recipients || [];
      action.contacts = recipients
        .filter(
          (r: any) => r.type === 'contact' || (!r.type && !r.expression && r.id)
        )
        .map((c: any) => ({ uuid: c.id, name: c.name }));
      action.groups = recipients
        .filter((r: any) => r.type === 'group')
        .map((g: any) => ({ uuid: g.id, name: g.name }));
      const legacy_vars = recipients
        .filter((r: any) => r.type === 'expression' || r.expression)
        .map((e: any) => e.value || e.name || e.id);
      if (legacy_vars.length > 0) {
        action.legacy_vars = legacy_vars;
      }
    }

    // Add exclusions if set
    if (formData.skipContactsInFlow) {
      action.exclusions = { in_a_flow: true };
    }

    return action;
  }
};
