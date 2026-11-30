import { expect } from '@open-wc/testing';
import { CustomEventType } from '../src/interfaces';
import { TicketContentList } from '../src/list/TicketContentList';
import {
  assertScreenshot,
  clearMockGets,
  getClip,
  getComponent,
  loadStore,
  mockGET,
  mockNow
} from './utils.test';

const TAG = 'temba-ticket-content-list';

const ticket = (
  uuid: string,
  name: string,
  extra: { ticket?: any; last_msg?: any } = {}
) => ({
  uuid: `contact-${uuid}`,
  name,
  first_name: name.split(' ')[0],
  scheme: 'tel',
  last_msg: extra.last_msg || null,
  ticket: {
    uuid,
    assignee: null,
    topic: { uuid: 'topic-1', name: 'General' },
    last_activity_on: '2026-05-11T13:00:00Z',
    closed_on: null,
    outcome: null,
    ...(extra.ticket || {})
  }
});

const getList = async (attrs: any = {}): Promise<TicketContentList> => {
  const list = (await getComponent(
    TAG,
    { agent: 'me@textit.com', workspace: 'Nyaruka', ...attrs },
    '',
    1200
  )) as TicketContentList;
  if ((list as any).loading || !(list as any).items.length) {
    await new Promise((resolve) =>
      list.addEventListener(CustomEventType.FetchComplete, resolve, {
        once: true
      })
    );
  }
  await list.updateComplete;
  return list;
};

const rowTexts = (list: TicketContentList): string[][] =>
  Array.from(list.shadowRoot.querySelectorAll('tr.row')).map((row) =>
    Array.from(row.querySelectorAll('td')).map((td) =>
      td.textContent.replace(/\s+/g, ' ').trim()
    )
  );

const headerLabels = (list: TicketContentList): string[] =>
  Array.from(list.shadowRoot.querySelectorAll('tr.header th'))
    .map((th) => th.textContent.replace(/\s+/g, ' ').trim())
    .filter((label) => label);

describe('temba-ticket-content-list', () => {
  let nowStub: any;
  beforeEach(() => {
    nowStub = mockNow('2026-05-11T14:00:00Z');
    clearMockGets();
  });
  afterEach(() => {
    nowStub.restore();
    clearMockGets();
  });

  it('shows each ticket as a row', async () => {
    mockGET(/\/ticket\/folder\/all\//, {
      results: [
        ticket('t1', 'Bob Smith', {
          ticket: {
            assignee: { email: 'me@textit.com', first_name: 'Me' }
          },
          last_msg: {
            text: 'On it',
            direction: 'O',
            sender: { email: 'me@textit.com' }
          }
        }),
        ticket('t2', 'Ann Lee', {
          ticket: {
            assignee: {
              email: 'jo@textit.com',
              first_name: 'Jo',
              last_name: 'Ng'
            }
          },
          last_msg: { text: 'Hello', direction: 'I' }
        }),
        ticket('t3', 'Cat', {
          last_msg: { text: 'Welcome', direction: 'O' }
        }),
        ticket('t4', 'Dan', {
          ticket: { closed_on: '2026-05-11T12:00:00Z', outcome: 'resolved' }
        }),
        ticket('t5', 'Eve', {
          ticket: { closed_on: '2026-05-11T12:00:00Z', outcome: 'idle' }
        })
      ],
      count: 3,
      paged_by: 'cursor'
    });

    // the store gives dates their format
    await loadStore();
    const list = await getList({ endpoint: '/ticket/folder/all/' });

    expect(headerLabels(list)).to.deep.equal([
      'Contact',
      'Last Message',
      'Topic',
      'Assignee',
      'Last Activity'
    ]);

    const rows = rowTexts(list);
    expect(rows.length).to.equal(5);
    expect(rows[0].slice(0, 4)).to.deep.equal([
      'Bob Smith',
      'You: On it',
      'General',
      'You'
    ]);
    expect(rows[1].slice(0, 4)).to.deep.equal([
      'Ann Lee',
      'Hello',
      'General',
      'Jo Ng'
    ]);
    expect(rows[2].slice(0, 4)).to.deep.equal([
      'Cat',
      'Nyaruka: Welcome',
      'General',
      'Unassigned'
    ]);
    expect(rows[3][1]).to.equal('--');
    expect(rows[3][4]).to.equal('Resolved');
    expect(rows[4][4]).to.equal('Expired');

    // closed tickets are marked as such
    const classes = Array.from(list.shadowRoot.querySelectorAll('tr.row')).map(
      (row) => row.classList.contains('closed')
    );
    expect(classes).to.deep.equal([false, false, false, true, true]);

    // the count is of open tickets
    const status = list.shadowRoot.querySelector('.pager-status');
    expect(status.textContent.trim()).to.equal('3 open');

    await assertScreenshot('content-list/tickets', getClip(list));
  });

  it('leaves out the assignee for a folder of the same assignee', async () => {
    mockGET(/\/ticket\/folder\/mine\//, {
      results: [ticket('t1', 'Bob')],
      count: 1,
      paged_by: 'cursor'
    });
    const list = await getList({
      endpoint: '/ticket/folder/mine/',
      'hide-assignee': true
    });
    expect(headerLabels(list)).to.deep.equal([
      'Contact',
      'Last Message',
      'Topic',
      'Last Activity'
    ]);
  });

  it('fires a row click with the ticket for the host to open', async () => {
    mockGET(/\/ticket\/folder\/all\//, {
      results: [ticket('t1', 'Bob')],
      count: 1,
      paged_by: 'cursor'
    });
    const list = await getList({ endpoint: '/ticket/folder/all/' });

    const row = list.shadowRoot.querySelector('tr.row') as HTMLElement;
    expect(row.classList.contains('clickable')).to.equal(true);

    const clicked = new Promise<any>((resolve) =>
      list.addEventListener(CustomEventType.RowClick, (e: CustomEvent) =>
        resolve(e.detail.item)
      )
    );
    row.click();
    expect((await clicked).ticket.uuid).to.equal('t1');
  });

  it('steps back through the pages of a folder, which only links forward', async () => {
    // a folder of only closed tickets on its later pages counts none open, but can still be paged
    mockGET(/before=2/, {
      results: [ticket('t3', 'Cat')],
      count: 0,
      paged_by: 'cursor'
    });
    mockGET(/before=1/, {
      results: [ticket('t2', 'Ann')],
      count: 0,
      next: '/ticket/folder/all/?before=2&before_id=2',
      paged_by: 'cursor'
    });
    mockGET(/\/ticket\/folder\/all\//, {
      results: [ticket('t1', 'Bob')],
      count: 0,
      next: '/ticket/folder/all/?before=1&before_id=1',
      paged_by: 'cursor'
    });

    const list = await getList({ endpoint: '/ticket/folder/all/' });
    const buttons = () =>
      Array.from(
        list.shadowRoot.querySelectorAll('.pager .page-btn')
      ) as HTMLElement[];
    const names = () => rowTexts(list).map((row) => row[0]);
    const step = async (index: number) => {
      const done = new Promise((resolve) =>
        list.addEventListener(CustomEventType.FetchComplete, resolve, {
          once: true
        })
      );
      buttons()[index].click();
      await done;
      await list.updateComplete;
    };

    expect(names()).to.deep.equal(['Bob']);
    expect(buttons()[0].hasAttribute('disabled')).to.equal(true);

    await step(1);
    expect(names()).to.deep.equal(['Ann']);
    expect(buttons()[0].hasAttribute('disabled')).to.equal(false);

    await step(1);
    expect(names()).to.deep.equal(['Cat']);
    expect(buttons()[1].hasAttribute('disabled')).to.equal(true);

    await step(0);
    expect(names()).to.deep.equal(['Ann']);

    await step(0);
    expect(names()).to.deep.equal(['Bob']);
    expect(buttons()[0].hasAttribute('disabled')).to.equal(true);
  });

  it('sorts on last activity to change its order, and shows the order given', async () => {
    mockGET(/sort=last_activity_on/, {
      results: [ticket('t2', 'Ann'), ticket('t1', 'Bob')],
      count: 2,
      paged_by: 'cursor'
    });
    mockGET(/\/ticket\/folder\/all\//, {
      results: [ticket('t1', 'Bob'), ticket('t2', 'Ann')],
      count: 2,
      paged_by: 'cursor'
    });

    const list = await getList({ endpoint: '/ticket/folder/all/' });
    const names = () => rowTexts(list).map((row) => row[0]);
    const fetched = () =>
      new Promise((resolve) =>
        list.addEventListener(CustomEventType.FetchComplete, resolve, {
          once: true
        })
      );
    const header = () =>
      Array.from(list.shadowRoot.querySelectorAll('tr.header th')).find((th) =>
        th.textContent.includes('Last Activity')
      ) as HTMLElement;

    expect(list.order).to.equal('newest');
    expect(names()).to.deep.equal(['Bob', 'Ann']);

    // only last activity can be sorted on
    const sortable = Array.from(
      list.shadowRoot.querySelectorAll('tr.header th.sortable')
    ).map((th) => th.textContent.trim());
    expect(sortable).to.deep.equal(['Last Activity']);

    // sorting on it ascending is oldest first
    let changed = new Promise<any>((resolve) =>
      list.addEventListener(
        CustomEventType.OrderChanged,
        (e: CustomEvent) => resolve(e.detail.order),
        { once: true }
      )
    );
    let done = fetched();
    header().click();
    await done;
    await list.updateComplete;
    expect(await changed).to.equal('oldest');
    expect(list.order).to.equal('oldest');
    expect(names()).to.deep.equal(['Ann', 'Bob']);

    // and descending is back to newest
    changed = new Promise<any>((resolve) =>
      list.addEventListener(
        CustomEventType.OrderChanged,
        (e: CustomEvent) => resolve(e.detail.order),
        { once: true }
      )
    );
    done = fetched();
    header().click();
    await done;
    await list.updateComplete;
    expect(await changed).to.equal('newest');
    expect(names()).to.deep.equal(['Bob', 'Ann']);

    // it's always one order or the other, so the next click is oldest again
    changed = new Promise<any>((resolve) =>
      list.addEventListener(
        CustomEventType.OrderChanged,
        (e: CustomEvent) => resolve(e.detail.order),
        { once: true }
      )
    );
    done = fetched();
    header().click();
    await done;
    await list.updateComplete;
    expect(await changed).to.equal('oldest');
    expect(names()).to.deep.equal(['Ann', 'Bob']);

    // and back to newest
    done = fetched();
    header().click();
    await done;
    await list.updateComplete;
    expect(list.order).to.equal('newest');

    // an order given, e.g. picked in the sheet, sorts to show it without firing
    let fired = false;
    list.addEventListener(CustomEventType.OrderChanged, () => (fired = true));
    done = fetched();
    list.order = 'oldest';
    await done;
    await list.updateComplete;
    expect(names()).to.deep.equal(['Ann', 'Bob']);
    expect(fired).to.equal(false);
  });

  it('starts in the order given', async () => {
    mockGET(/sort=last_activity_on/, {
      results: [ticket('t2', 'Ann')],
      count: 1,
      paged_by: 'cursor'
    });
    const list = await getList({
      endpoint: '/ticket/folder/all/',
      order: 'oldest'
    });
    expect(rowTexts(list).map((row) => row[0])).to.deep.equal(['Ann']);
  });
});
