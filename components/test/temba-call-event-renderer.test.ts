import { expect, fixture, html } from '@open-wc/testing';
import { renderCallEvent } from '../src/events/eventRenderers';
import { CallEvent } from '../src/events';

const makeEvent = (type = 'call_created'): CallEvent =>
  ({
    type,
    uuid: 'evt-1',
    created_on: new Date('2025-06-01T00:00:00Z'),
    call: {
      uuid: 'call-1',
      urn: 'tel:+250788111111',
      channel: { uuid: 'channel-1', name: 'Twilio' }
    }
  }) as unknown as CallEvent;

const render = async (event: CallEvent, logsAfter: Date = null) =>
  fixture(html`<div>${renderCallEvent(event, logsAfter)}</div>`);

describe('renderCallEvent', () => {
  it('links to the logs of the call', async () => {
    for (const type of ['call_created', 'call_received']) {
      const el = await render(makeEvent(type), new Date(0));
      const link = el.querySelector('a');
      expect(link, type).to.exist;
      expect(link.getAttribute('href')).to.equal(
        '/channels/channel/logs/channel-1/call/call-1/'
      );
      // the pill's own text stays its accessible name
      expect(link.hasAttribute('aria-label')).to.be.false;
      expect(link.dataset.sheetTitle).to.equal('Channel log');
    }
  });

  it("doesn't link when logs can't be shown", async () => {
    // no permission to see them
    expect((await render(makeEvent())).querySelector('a')).to.be.null;

    // or they've been deleted
    const later = new Date('2025-07-01T00:00:00Z');
    expect((await render(makeEvent(), later)).querySelector('a')).to.be.null;

    // or there's no call to show the logs of
    const missed = {
      type: 'call_missed',
      uuid: 'evt-2',
      created_on: new Date()
    } as unknown as CallEvent;
    expect((await render(missed, new Date(0))).querySelector('a')).to.be.null;
  });
});
