import { expect, fixture, html } from '@open-wc/testing';
import { stub } from 'sinon';
import { Sheet } from '../src/layout/Sheet';
import { SHEET_PEEK } from '../src/layout/Modal';
import { openLinkInSheet } from '../src/layout/sheets';
import {
  clearMockGets,
  clearMockPosts,
  loadStore,
  mockGET,
  mockPOST,
  removeSharedSheet,
  waitForCondition
} from './utils.test';

const getSheet = async (): Promise<Sheet> =>
  (await fixture(html`<temba-sheet></temba-sheet>`)) as Sheet;

describe('temba-sheet', () => {
  afterEach(() => {
    clearMockGets();
    clearMockPosts();
    document.cookie = 'csrftoken=; path=/; max-age=0';
    removeSharedSheet();
  });

  const LOG =
    '<template data-sheet-chrome data-header="Twilio Log" data-subtitle="Logs are kept for 7 days."><span class="logo"></span></template><div id="log">a log</div>';

  it('takes its header and icon from a view which titles itself', async () => {
    mockGET(/\/sheet\/log/, LOG);

    const sheet = await getSheet();
    sheet.showTitled('/sheet/log', 'Channel log');

    // until it loads there's the header it was opened with
    expect(sheet.current.header).to.equal('Channel log');
    await waitForCondition(() => !!sheet.querySelector('#log'));
    await sheet.updateComplete;

    expect(sheet.current.header).to.equal('Twilio Log');
    expect(sheet.current.subtitle).to.equal('Logs are kept for 7 days.');
    expect(
      sheet.querySelectorAll(':scope > .logo[slot="icon"]')
    ).to.have.length(1);

    // going deeper within the view keeps its icon
    mockGET(/\/sheet\/deeper/, '<div id="deeper">deeper</div>');
    sheet.push('/sheet/deeper', 'Deeper');
    await waitForCondition(() => !!sheet.querySelector('#deeper'));
    expect(
      sheet.querySelectorAll(':scope > .logo[slot="icon"]')
    ).to.have.length(1);
    sheet.back();
    await waitForCondition(() => !!sheet.querySelector('#log'));
    expect(
      sheet.querySelectorAll(':scope > .logo[slot="icon"]')
    ).to.have.length(1);

    // but the icon goes when the sheet is opened on something else
    mockGET(/\/sheet\/plain/, '<div id="plain">plain</div>');
    sheet.show('/sheet/plain', 'Plain');
    await waitForCondition(() => !!sheet.querySelector('#plain'));
    expect(sheet.querySelector(':scope > [slot="icon"]')).to.be.null;
  });

  it('layers over a sheet it opens over, which peeks out above it', async () => {
    mockGET(/\/sheet\/contact/, '<div id="contact">a contact</div>');
    mockGET(/\/sheet\/log/, '<div id="log">a log</div>');

    const panelOf = (sheet: Sheet) =>
      sheet.shadowRoot
        .querySelector('temba-modal')
        .shadowRoot.querySelector('.panel') as HTMLElement;

    const contact = await getSheet();
    contact.show('/sheet/contact', 'Contact', '', 1920);
    await waitForCondition(() => !!contact.querySelector('#contact'));

    // e.g. a message's log, from the contact's chat, at the default width
    const log = await getSheet();
    log.show('/sheet/log', 'Log');
    await waitForCondition(() => !!log.querySelector('#log'));
    await (log.shadowRoot.querySelector('temba-modal') as any).updateComplete;

    const under = panelOf(contact).getBoundingClientRect();
    const over = panelOf(log).getBoundingClientRect();
    expect(over.top - under.top).to.equal(SHEET_PEEK);
    expect(over.left).to.equal(under.left);
    expect(over.right).to.equal(under.right);
    expect(over.bottom).to.equal(under.bottom);

    // closing it, the next one opened sits where a sheet usually does
    log.close(true);
    contact.close(true);
    await waitForCondition(() => !panelOf(contact));
    await waitForCondition(() => !panelOf(log));
    log.show('/sheet/log', 'Log');
    await waitForCondition(() => !!log.querySelector('#log'));
    await (log.shadowRoot.querySelector('temba-modal') as any).updateComplete;
    expect(panelOf(log).getBoundingClientRect().top).to.equal(under.top);
  });

  it('is headed by a title element the view gives', async () => {
    mockGET(
      /\/sheet\/contact/,
      '<template data-sheet-chrome data-header="Bob"><div slot="title" class="contact-title">Bob ☰</div></template><div id="contact">a contact</div>'
    );

    const sheet = await getSheet();
    sheet.showTitled('/sheet/contact', '', 1920);
    await waitForCondition(() => !!sheet.querySelector('#contact'));
    await sheet.updateComplete;

    // in place of the header text, which is left for screen readers
    const title = sheet.querySelector(':scope > .contact-title[slot="title"]');
    expect(title).to.exist;
    expect(sheet.current.header).to.equal('Bob');
    expect(
      (title as HTMLElement).assignedSlot,
      'the title is slotted into the header'
    ).to.exist;
    expect(sheet.querySelector(':scope > [slot="icon"]')).to.equal(null);

    // and it goes when the sheet is opened on something else
    mockGET(/\/sheet\/plain/, '<div id="plain">plain</div>');
    sheet.show('/sheet/plain', 'Plain');
    await waitForCondition(() => !!sheet.querySelector('#plain'));
    expect(sheet.querySelector(':scope > [slot="title"]')).to.equal(null);
  });

  it('runs the scripts in its content and keeps its data blocks', async () => {
    mockGET(
      /\/sheet\/scripted/,
      '<div id="scripted"></div>' +
        '<script type="application/json" id="scripted-data">{"name": "Bob"}</script>' +
        '<script>document.querySelector("#scripted").textContent = JSON.parse(document.getElementById("scripted-data").textContent).name;</script>'
    );

    const sheet = await getSheet();
    sheet.show('/sheet/scripted', 'Scripted');
    await waitForCondition(
      () => sheet.querySelector('#scripted')?.textContent === 'Bob'
    );

    const data = sheet.querySelector('#scripted-data') as HTMLScriptElement;
    expect(data.type).to.equal('application/json');
  });

  it('stays under a dialog opened from it, which takes its own Escape', async () => {
    mockGET(/\/sheet\/contact/, '<div id="contact">a contact</div>');
    const sheet = await getSheet();
    sheet.show('/sheet/contact', 'Contact');
    await waitForCondition(() => !!sheet.querySelector('#contact'));

    // e.g. starting a flow from the contact, in the page's shared dialog
    const dialog = (await fixture(
      html`<temba-dialog header="Start Flow" open
        ><input id="flow"
      /></temba-dialog>`
    )) as HTMLElement;
    await (dialog as any).updateComplete;

    const zOf = (el: Element) => Number(getComputedStyle(el).zIndex);
    const sheetRoot = sheet.shadowRoot
      .querySelector('temba-modal')
      .shadowRoot.querySelector('.root');
    expect(zOf(dialog)).to.be.greaterThan(zOf(sheetRoot));

    // an Escape is the dialog's, whether focus is in it or e.g. left on the
    // page by a click on its mask
    const escape = () =>
      new KeyboardEvent('keydown', {
        key: 'Escape',
        bubbles: true,
        composed: true,
        cancelable: true
      });
    dialog.querySelector('#flow').dispatchEvent(escape());
    expect(sheet.open).to.equal(true);
    document.body.dispatchEvent(escape());
    expect(sheet.open).to.equal(true);

    // once the dialog's gone, Escape is the sheet's again
    (dialog as any).open = false;
    await (dialog as any).updateComplete;
    document.body.dispatchEvent(escape());
    await waitForCondition(() => !sheet.open);
  });

  it('keeps the header and icon it was opened with', async () => {
    mockGET(/\/sheet\/log/, LOG);

    const sheet = (await fixture(
      html`<temba-sheet><b slot="icon"></b></temba-sheet>`
    )) as Sheet;
    sheet.show('/sheet/log', 'Mine', 'My subtitle');
    await waitForCondition(() => !!sheet.querySelector('#log'));

    expect(sheet.current.header).to.equal('Mine');
    expect(sheet.current.subtitle).to.equal('My subtitle');
    expect(sheet.querySelectorAll(':scope > [slot="icon"]')).to.have.length(1);
    expect(sheet.querySelector(':scope > b[slot="icon"]')).to.exist;
  });

  it('closes when a link in its content leaves the page', async () => {
    mockGET(
      /\/sheet\/log/,
      '<temba-anchor id="contact" href="/contact/read/1/">Bob</temba-anchor>'
    );

    // the page's own handler for these links keeps the click to itself
    const original = (window as any).goto;
    const went: MouseEvent[] = [];
    (window as any).goto = (event: MouseEvent) => {
      event.stopPropagation();
      event.preventDefault();
      went.push(event);
    };

    try {
      const sheet = await getSheet();

      // a click on the link's text is one on the slot showing it
      const open = async (): Promise<HTMLElement> => {
        sheet.show('/sheet/log', 'Log');
        await waitForCondition(() => !!sheet.querySelector('#contact'));
        const anchor = sheet.querySelector('#contact') as any;
        await anchor.updateComplete;
        return anchor.shadowRoot.querySelector('slot');
      };
      const click = (init: MouseEventInit = {}) =>
        new MouseEvent('click', { bubbles: true, composed: true, ...init });

      // a click asking for a new tab leaves the page where it is, and us open
      let text = await open();
      text.dispatchEvent(click({ metaKey: true }));
      expect(went).to.have.length(1);
      expect(sheet.open).to.be.true;

      // any other click has the page leave, whatever else is held
      text.dispatchEvent(click({ ctrlKey: true }));
      expect(went).to.have.length(2);
      expect(sheet.open).to.be.false;

      text = await open();
      text.dispatchEvent(click());
      expect(went).to.have.length(3);
      expect(sheet.open).to.be.false;
    } finally {
      (window as any).goto = original;
    }
  });

  it('gives focus back to what opened it from inside a component', async () => {
    mockGET(/\/sheet\/log/, LOG);

    const host = (await fixture(html`<div></div>`)) as HTMLElement;
    const root = host.attachShadow({ mode: 'open' });
    root.innerHTML = '<button>open</button>';
    const button = root.querySelector('button');
    button.focus();
    expect(button.matches(':focus-visible')).to.be.true;

    const sheet = await getSheet();
    sheet.show('/sheet/log', 'Log');
    await waitForCondition(() => !!sheet.querySelector('#log'));
    await waitForCondition(() => root.activeElement !== button);

    sheet.close();
    await waitForCondition(() => root.activeElement === button);
  });

  it('asks before closing over unsaved changes', async () => {
    mockGET(/\/sheet\/log/, LOG);
    const store = await loadStore();
    const sheet = await getSheet();
    sheet.show('/sheet/log', 'Log');
    await waitForCondition(() => !!sheet.querySelector('#log'));

    // e.g. a note being edited in it
    let cleaned = false;
    const note = { markClean: () => (cleaned = true) };
    store.markDirty(note);

    const confirm = stub(window, 'confirm');
    try {
      // which can be kept
      confirm.returns(false);
      sheet.close();
      expect(confirm.callCount).to.equal(1);
      expect(sheet.open).to.be.true;

      // or thrown away with the sheet
      confirm.returns(true);
      sheet.close();
      expect(sheet.open).to.be.false;
      expect(cleaned).to.be.true;
      expect(store.getDirtyMessage()).to.be.undefined;

      // and with nothing unsaved it just closes
      sheet.show('/sheet/log', 'Log');
      await waitForCondition(() => !!sheet.querySelector('#log'));
      sheet.close();
      expect(confirm.callCount).to.equal(2);
      expect(sheet.open).to.be.false;
    } finally {
      confirm.restore();
      store.remove();
    }
  });

  it('shares a sheet over the page for links which open in one', async () => {
    mockGET(/\/sheet\/log/, LOG);

    const link = (await fixture(
      html`<a
        href="/sheet/log"
        aria-label="Channel log"
        @click=${openLinkInSheet}
        >log</a
      >`
    )) as HTMLAnchorElement;

    // a click asking for a new tab is left alone
    const modified = new MouseEvent('click', {
      metaKey: true,
      cancelable: true
    });
    link.addEventListener('click', (e) => e.metaKey && e.preventDefault(), {
      capture: true
    });
    link.dispatchEvent(modified);
    expect(document.querySelector('temba-sheet[data-shared]')).to.be.null;

    const click = new MouseEvent('click', { cancelable: true });
    link.dispatchEvent(click);
    expect(click.defaultPrevented).to.be.true;

    const sheet = document.querySelector('temba-sheet[data-shared]') as Sheet;
    expect(sheet.parentElement).to.equal(document.body);

    // the link's label is its header until the view gives its own
    expect(sheet.current.header).to.equal('Channel log');
    await waitForCondition(() => !!sheet.querySelector('#log'));
    expect(sheet.open).to.be.true;
    expect(sheet.current.header).to.equal('Twilio Log');

    // going back or forward leaves the page it was opened over, so closes it
    window.dispatchEvent(new PopStateEvent('popstate'));
    expect(sheet.open).to.be.false;

    // and it's reused the next time
    link.dispatchEvent(new MouseEvent('click', { cancelable: true }));
    expect(sheet.open).to.be.true;
    expect(
      document.querySelectorAll('temba-sheet[data-shared]')
    ).to.have.length(1);
  });

  it('submits a form in its content and shows what comes back', async () => {
    mockGET(
      /\/sheet\/reconnect/,
      '<form id="reconnect" method="post" action="/sheet/reconnect"><input type="hidden" name="csrfmiddlewaretoken" value="stale"><input name="token" value="abc"></form>'
    );
    mockPOST(
      /\/sheet\/reconnect/,
      '<p class="errorlist">Unable to reconnect</p>'
    );

    const sheet = await getSheet();
    sheet.show('/sheet/reconnect', 'Reconnect');
    await waitForCondition(() => !!sheet.querySelector('#reconnect'));

    // a sign-in popup may have replaced the CSRF cookie since the form was rendered, so it posts the current one
    document.cookie = 'csrftoken=fresh; path=/';

    // a script of the content's submitting the form directly goes through the sheet, without leaving the page
    (sheet.querySelector('#reconnect') as HTMLFormElement).submit();
    await waitForCondition(() => !!sheet.querySelector('.errorlist'));

    const posted = (window.fetch as any)
      .getCalls()
      .find((c) => c.args[1]?.method === 'POST');
    expect(posted.args[0]).to.equal('/sheet/reconnect');
    expect(posted.args[1].body).to.equal('csrfmiddlewaretoken=fresh&token=abc');
    expect(posted.args[1].headers['X-Temba-Sheet']).to.equal('1');

    expect(sheet.querySelector('#reconnect')).to.be.null;
    expect(sheet.querySelector('.errorlist').textContent).to.equal(
      'Unable to reconnect'
    );
    expect(sheet.open).to.be.true;
  });

  it('shows where a form sends it next in its place', async () => {
    mockGET(
      /\/sheet\/request/,
      '<form id="request" method="post" action="/sheet/request"><button name="method" value="sms" type="submit">Send</button></form>'
    );
    mockPOST(/\/sheet\/request/, '', { 'X-Temba-Success': '/sheet/verify' });
    mockGET(/\/sheet\/verify/, '<p class="verify">Enter the code</p>');

    const sheet = await getSheet();
    sheet.show('/sheet/request', 'Verify Number');
    await waitForCondition(() => !!sheet.querySelector('#request'));

    // the button which submitted it goes along, as it would natively
    (sheet.querySelector('#request button') as HTMLButtonElement).click();
    await waitForCondition(() => !!sheet.querySelector('.verify'));

    const posted = (window.fetch as any)
      .getCalls()
      .find(
        (c) => c.args[0] === '/sheet/request' && c.args[1]?.method === 'POST'
      );
    expect(posted.args[1].body).to.equal('method=sms');
    expect(sheet.depth).to.equal(1);
    expect(sheet.current.endpoint).to.equal('/sheet/verify');
  });

  it('says when a submit fails', async () => {
    mockGET(
      /\/sheet\/broken/,
      '<form id="broken" method="post" action="/sheet/broken"></form>'
    );
    mockPOST(/\/sheet\/broken/, 'Server Error', {}, '500');

    const sheet = await getSheet();
    sheet.show('/sheet/broken', 'Broken');
    await waitForCondition(() => !!sheet.querySelector('#broken'));

    (sheet.querySelector('#broken') as HTMLFormElement).submit();
    await waitForCondition(() => !!sheet.querySelector('.dash-empty'));
    expect(sheet.querySelector('.dash-empty').textContent).to.equal(
      'Something went wrong submitting this.'
    );
  });

  it('leaves forms which do not post to submit as they would', async () => {
    mockGET(
      /\/sheet\/search/,
      '<form id="search" action="/sheet/search"><input name="q"></form>'
    );

    const sheet = await getSheet();
    sheet.show('/sheet/search', 'Search');
    await waitForCondition(() => !!sheet.querySelector('#search'));

    const form = sheet.querySelector('#search') as HTMLFormElement;
    expect(form.submit).to.equal(HTMLFormElement.prototype.submit);

    // its submit isn't ours to stop
    const event = new SubmitEvent('submit', {
      bubbles: true,
      cancelable: true
    });
    form.dispatchEvent(event);
    expect(event.defaultPrevented).to.be.false;
  });
});
