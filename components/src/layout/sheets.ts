import { msg } from '@lit/localize';
import { CustomEventType } from '../interfaces';
import type { Sheet } from './Sheet';

const SHARED = 'temba-sheet[data-shared]';

const MESSAGE_LOG_PARAM = 'message-log';
const ID = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}';
const MESSAGE_LOG_PATH = new RegExp(
  `^/channels/channel/logs/${ID}/(?:msg|call)/${ID}/$`
);

const setMessageLogParam = (endpoint: string | null): void => {
  const url = new URL(window.location.href);
  if (endpoint) {
    url.searchParams.set(MESSAGE_LOG_PARAM, endpoint);
  } else {
    url.searchParams.delete(MESSAGE_LOG_PARAM);
  }
  // Keep the host page's SPA and list history state.
  window.history.replaceState(window.history.state, '', url);
};

const readMessageLogParam = (): string | null =>
  new URLSearchParams(window.location.search).get(MESSAGE_LOG_PARAM);

/** The sheet shared by links which open in one, over whatever page is showing */
const getSharedSheet = (): Sheet => {
  let sheet = document.querySelector(SHARED) as Sheet;
  if (!sheet) {
    sheet = document.createElement('temba-sheet') as Sheet;
    sheet.setAttribute('data-shared', '');
    document.body.appendChild(sheet);
    sheet.addEventListener(CustomEventType.DialogHidden, (event) => {
      if (
        event.target === sheet &&
        sheet.hasAttribute('data-message-log') &&
        sheet.current?.endpoint === readMessageLogParam()
      ) {
        setMessageLogParam(null);
      }
    });
  }
  return sheet;
};

const restoreMessageLog = (event?: Event): void => {
  const endpoint = readMessageLogParam();
  const sheet = document.querySelector(SHARED) as Sheet;
  if (endpoint && MESSAGE_LOG_PATH.test(endpoint)) {
    const logSheet = getSharedSheet();
    logSheet.setAttribute('data-message-log', '');
    if (!logSheet.open || logSheet.current?.endpoint !== endpoint) {
      logSheet.showTitled(endpoint, msg('Channel log'));
    }
  } else if (
    event?.type === 'popstate' ||
    sheet?.hasAttribute('data-message-log')
  ) {
    sheet?.close();
  }
};

window.addEventListener('popstate', restoreMessageLog);
document.addEventListener('temba-spa-ready', restoreMessageLog, true);
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', restoreMessageLog, {
    once: true
  });
} else {
  queueMicrotask(restoreMessageLog);
}

/**
 * A click handler for a link to a view which opens in a sheet elsewhere, e.g.
 * a message's channel logs, to open it in one over the page. The view gives
 * its own header and icon, and the link's `data-sheet-title`, or failing that
 * its label, stands in until it loads.
 *
 * The click is the link's alone - it goes no further, so that neither a row
 * the link is in nor the page takes it as its own to navigate with. One asking
 * for a new tab or window is left to the browser, which opens the view as a
 * page of its own.
 */
export const openLinkInSheet = (event: MouseEvent): void => {
  event.stopPropagation();
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) {
    return;
  }
  const link = event.currentTarget as HTMLAnchorElement;
  event.preventDefault();
  const endpoint = link.getAttribute('href');
  const sheet = getSharedSheet();
  const share =
    MESSAGE_LOG_PATH.test(endpoint) &&
    event
      .composedPath()
      .some(
        (node) =>
          node instanceof Element &&
          node.hasAttribute('data-share-message-logs')
      );
  if (share) {
    setMessageLogParam(endpoint);
  } else if (
    sheet.hasAttribute('data-message-log') &&
    sheet.current?.endpoint === readMessageLogParam()
  ) {
    setMessageLogParam(null);
  }
  sheet.toggleAttribute('data-message-log', share);
  sheet.showTitled(
    endpoint,
    link.dataset.sheetTitle || link.getAttribute('aria-label') || ''
  );
};
