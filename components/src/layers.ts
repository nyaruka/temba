import { unsafeCSS } from 'lit';

/**
 * How what shows over the page stacks. A modal's frame, e.g. a sheet, sits
 * over the page, and what the page keeps for any view to open - its shared
 * dialogs, the lightbox and toasts - sits over that, since a view in a sheet
 * opens them too, e.g. starting a flow from a contact.
 */
export const MODAL_LAYER = unsafeCSS(10001);
export const OVER_MODAL_LAYER = unsafeCSS(10002);

/**
 * The dialogs showing over modals. Escape belongs to the topmost layer, so a
 * modal leaves it alone while any of these show, wherever focus is.
 */
export const showingOverModals = new Set<Element>();
