import { css, html, PropertyValues, TemplateResult } from 'lit';
import { msg, str } from '@lit/localize';
import { property } from 'lit/decorators.js';
import { ContentList, ContentListColumn } from './ContentList';
import { Contact, CustomEventType } from '../interfaces';
import { formatCount } from '../utils';
import {
  RealtimeSubscription,
  subscribeToOrganizationTickets
} from '../live/Realtime';

const EMPTY = '--';

export type TicketOrder = 'newest' | 'oldest';

// the sorts which show oldest open tickets first, and newest activity first,
// which is the folder's default so it needn't ask for it
const ORDER_OLDEST_SORT = 'last_activity_on';
const ORDER_NEWEST_SORT = '-last_activity_on';

// the least time between refreshes driven by tickets_changed, so however many
// events a busy workspace publishes the list makes at most one fetch per window
export const TICKET_TABLE_REFRESH_THROTTLE = 3000;

/**
 * The tickets in a folder as a standard list page. Each row is a ticket, read
 * from the folder endpoint the ticket sheet's list uses too, in its
 * contact-centric shape. Rows don't navigate: the host opens the ticket over
 * the page from `temba-row-click`.
 *
 * Its order is the user's, which the ticket sheet's list shows in too: newest
 * activity first, or oldest open tickets first. Sorting on the last activity
 * column changes it, and it's given as `order` to show in. Either way it fires
 * `temba-order-changed` when it changes.
 *
 * The list stays current while it's on the page, re-reading the page it's on
 * whenever the workspace says its tickets changed.
 */
export class TicketContentList extends ContentList<Contact> {
  static get styles() {
    return css`
      ${ContentList.styles}

      .contact-cell {
        display: flex;
        align-items: center;
        gap: 2px;
        min-width: 0;
      }

      /* the user circle's 26px scaled to 20px, which keeps its own
         spacing to the name */
      .contact-cell .avatar {
        flex-shrink: 0;
        --temba-scale: 0.77;
      }

      .contact-name {
        min-width: 0;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        font-weight: var(--w-semibold, 600);
        color: var(--text-1);
      }

      .from {
        color: var(--text-3);
      }

      .muted {
        color: var(--text-3);
      }

      tr.row.closed .contact-name {
        font-weight: normal;
        color: var(--text-2);
      }
    `;
  }

  // the current user's email, so their own messages and tickets read as You
  @property({ type: String })
  agent = '';

  // who an automated message, e.g. from a flow, is shown as being from
  @property({ type: String })
  workspace = '';

  // leave out the assignee column, for a folder where it's the same on every
  // row, e.g. the user's own tickets
  @property({ type: Boolean, attribute: 'hide-assignee' })
  hideAssignee = false;

  // newest: most recent activity first. oldest: open tickets only, least
  // recent activity first
  @property({ type: String })
  order: TicketOrder = 'newest';

  private ticketsWatch: RealtimeSubscription = null;
  private refreshTimer: number = null;
  private lastRefreshAt = 0;

  constructor() {
    super();
    this.pageSize = 100;
    this.minTableWidth = '720px';
  }

  /** The count the folder gives is of its open tickets, not every row */
  protected totalLabel(): string {
    return msg(str`${formatCount(this.total)} open`);
  }

  protected defaultEmptyMessage(): string {
    return msg('No tickets');
  }

  protected buildColumns(): ContentListColumn[] {
    const columns: ContentListColumn[] = [
      {
        key: 'contact',
        label: msg('Contact'),
        width: '220px',
        pinned: true,
        resizable: true
      },
      { key: 'last_msg', label: msg('Last Message'), grow: true },
      { key: 'topic', label: msg('Topic'), maxWidth: '200px' }
    ];
    if (!this.hideAssignee) {
      columns.push({
        key: 'assignee',
        label: msg('Assignee'),
        maxWidth: '200px'
      });
    }
    columns.push({
      key: 'last_activity_on',
      label: msg('Last Activity'),
      align: 'right',
      sortable: true
    });
    return columns;
  }

  /** The order a sort shows the list in - only the last activity ascending is oldest first */
  private orderOf(sort: string): TicketOrder {
    return sort === ORDER_OLDEST_SORT ? 'oldest' : 'newest';
  }

  /** The list is always in one order or the other, so its header just switches between them */
  protected nextSort(): string {
    return this.order === 'oldest' ? ORDER_NEWEST_SORT : ORDER_OLDEST_SORT;
  }

  protected willUpdate(changes: PropertyValues): void {
    if (changes.has('order')) {
      // given an order, sort to show it, fetching again if we've already shown another
      const sort =
        this.order === 'oldest' ? ORDER_OLDEST_SORT : ORDER_NEWEST_SORT;
      if (this.sort !== sort) {
        const refetch = this.orderOf(this.sort) !== this.order;
        this.sort = sort;
        if (this.hasUpdated && refetch) {
          this.refreshKey = String(Date.now());
        }
      }
    } else if (changes.has('sort') && this.orderOf(this.sort) !== this.order) {
      // sorted on a column header, which changes our order
      this.order = this.orderOf(this.sort);
      this.fireCustomEvent(CustomEventType.OrderChanged, { order: this.order });
    }
    super.willUpdate(changes);
  }

  protected updated(changes: Map<PropertyKey, unknown>): void {
    super.updated(changes);
    if (changes.has('hideAssignee')) {
      this.refreshColumns();
    }
  }

  /** Rows are tickets, but the endpoint's items are their contacts */
  protected rowId(item: Contact): string {
    return item.ticket?.uuid || super.rowId(item);
  }

  protected isRowClickable(): boolean {
    return true;
  }

  protected getRowClass(item: Contact): string {
    return item.ticket?.closed_on ? 'closed' : '';
  }

  private userName(user: {
    email?: string;
    first_name?: string;
    last_name?: string;
  }): string {
    if (user.email && user.email === this.agent) {
      return msg('You');
    }
    const name = [user.first_name, user.last_name].filter(Boolean).join(' ');
    return name || user.email || '';
  }

  protected renderCell(
    item: Contact,
    column: ContentListColumn
  ): TemplateResult | string {
    const ticket = item.ticket;
    switch (column.key) {
      case 'contact':
        // a small avatar, sized to the row, without the channel the bigger
        // ones show on their corner
        return html`<div class="contact-cell">
          <temba-user
            class="avatar"
            name=${item.first_name ? item.name : ''}
          ></temba-user>
          <span class="contact-name" title=${item.name || ''}
            >${item.name}</span
          >
        </div>`;
      case 'last_msg':
        return this.renderLastMessage(item);
      case 'topic':
        return ticket?.topic
          ? html`<span title=${ticket.topic.name}>${ticket.topic.name}</span>`
          : EMPTY;
      case 'assignee':
        return ticket?.assignee
          ? this.userName(ticket.assignee)
          : html`<span class="muted">${msg('Unassigned')}</span>`;
      case 'last_activity_on':
        if (ticket?.closed_on) {
          return ticket.outcome === 'idle'
            ? this.renderStatusPill('neutral', msg('Expired'))
            : this.renderStatusPill('active', msg('Resolved'));
        }
        return html`<temba-date
          value=${ticket?.last_activity_on}
          display="timedate"
        ></temba-date>`;
      default:
        return super.renderCell(item, column);
    }
  }

  /** The contact's last message, with who sent it when it was one of ours */
  private renderLastMessage(item: Contact): TemplateResult | string {
    const last = item.last_msg as any;
    if (!last) {
      return EMPTY;
    }

    const text = last.text
      ? html`${last.text}`
      : last.attachments?.length
        ? ''
        : html`<i>${msg('Unsupported Message')}</i>`;

    const from =
      last.direction === 'O'
        ? last.sender
          ? this.userName(last.sender)
          : this.workspace
        : null;

    return this.renderMessageCell(
      html`${from ? html`<span class="from">${from}: </span>` : null}${text}`,
      last.attachments,
      ''
    );
  }

  public connectedCallback(): void {
    super.connectedCallback();
    this.ticketsWatch = subscribeToOrganizationTickets((event) => {
      if (event?.type === 'tickets_changed') {
        this.scheduleRefresh();
      }
    });
  }

  public disconnectedCallback(): void {
    super.disconnectedCallback();
    if (this.ticketsWatch) {
      this.ticketsWatch.unsubscribe();
      this.ticketsWatch = null;
    }
    window.clearTimeout(this.refreshTimer);
    this.refreshTimer = null;
  }

  private scheduleRefresh(): void {
    if (this.refreshTimer) {
      return;
    }
    const wait = Math.max(
      0,
      this.lastRefreshAt + TICKET_TABLE_REFRESH_THROTTLE - Date.now()
    );
    this.refreshTimer = window.setTimeout(() => {
      this.refreshTimer = null;
      this.lastRefreshAt = Date.now();
      this.refresh();
      this.fireCustomEvent(CustomEventType.Refreshed);
    }, wait);
  }
}
