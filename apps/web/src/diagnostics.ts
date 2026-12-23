export type DiagnosticsCategory = 'SYSTEM' | 'UI' | 'CHAT' | 'AGENT' | 'NETWORK' | 'STATE' | 'ERROR' | 'WARN' | 'INFO';

export type DiagnosticsEvent = {
  id: string;
  timestamp: string;
  category: DiagnosticsCategory;
  component: string;
  action: string;
  reason: string;
  message: string;
  details?: unknown;
  type: DiagnosticsCategory;
};

export type DiagnosticsInput = {
  category: DiagnosticsCategory;
  component: string;
  action: string;
  reason: string;
  message?: string;
  details?: unknown;
};

type DiagnosticsSubscriber = (events: DiagnosticsEvent[]) => void;

const storageKey = 'ai-dev-console:debug-logs';
const maxEvents = 300;
const subscribers = new Set<DiagnosticsSubscriber>();

let isEnabled = false;
let events = readStoredEvents();

function createId() {
  if (globalThis.crypto?.randomUUID) {
    return globalThis.crypto.randomUUID();
  }

  return `event-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

function normalizeCategory(value: unknown): DiagnosticsCategory {
  const normalized = String(value ?? 'INFO').toUpperCase();
  if (
    normalized === 'SYSTEM' ||
    normalized === 'UI' ||
    normalized === 'CHAT' ||
    normalized === 'AGENT' ||
    normalized === 'NETWORK' ||
    normalized === 'STATE' ||
    normalized === 'ERROR' ||
    normalized === 'WARN' ||
    normalized === 'INFO'
  ) {
    return normalized;
  }

  return 'INFO';
}

function normalizeDetails(value: unknown) {
  if (value instanceof Error) {
    return { name: value.name, message: value.message, stack: value.stack };
  }

  if (value && typeof value === 'object') {
    try {
      JSON.stringify(value);
      return value;
    } catch {
      return { value: String(value) };
    }
  }

  return value === undefined ? undefined : { value: String(value) };
}

function readStoredEvents() {
  try {
    const rawEvents = window.sessionStorage.getItem(storageKey);
    if (!rawEvents) return [];
    const parsed = JSON.parse(rawEvents);
    if (!Array.isArray(parsed)) return [];
    return parsed.slice(-maxEvents).map((event): DiagnosticsEvent => {
      const category = normalizeCategory(event.category ?? event.type);
      return {
        id: String(event.id ?? createId()),
        timestamp: String(event.timestamp ?? new Date().toISOString()),
        category,
        component: String(event.component ?? 'Diagnostics'),
        action: String(event.action ?? event.message ?? 'legacy_event'),
        reason: String(event.reason ?? event.details?.reason ?? 'session_restore'),
        message: String(event.message ?? event.action ?? 'Diagnostics event'),
        details: event.details,
        type: category,
      };
    });
  } catch {
    return [];
  }
}

function writeStoredEvents() {
  try {
    window.sessionStorage.setItem(storageKey, JSON.stringify(events.slice(-maxEvents)));
  } catch {
    // Diagnostics must never break the product flow.
  }
}

function publish() {
  const snapshot = [...events];
  subscribers.forEach((subscriber) => subscriber(snapshot));
}

function appendEvent(input: DiagnosticsInput) {
  const event: DiagnosticsEvent = {
    id: createId(),
    timestamp: new Date().toISOString(),
    category: input.category,
    component: input.component,
    action: input.action,
    reason: input.reason,
    message: input.message ?? input.action,
    details: normalizeDetails(input.details),
    type: input.category,
  };

  events = [...events, event].slice(-maxEvents);
  writeStoredEvents();
  publish();
}

export const Diagnostics = {
  log(input: DiagnosticsInput) {
    if (!isEnabled) return;
    appendEvent(input);
  },

  setEnabled(nextEnabled: boolean, reason = 'debug_mode') {
    if (isEnabled === nextEnabled) return;

    if (nextEnabled) {
      isEnabled = true;
      appendEvent({
        category: 'SYSTEM',
        component: 'DebugMode',
        action: 'DEBUG_MODE_ENABLED',
        reason,
        message: 'Debug Mode enabled',
      });
      return;
    }

    appendEvent({
      category: 'SYSTEM',
      component: 'DebugMode',
      action: 'DEBUG_MODE_DISABLED',
      reason,
      message: 'Debug Mode disabled',
    });
    isEnabled = false;
  },

  subscribe(subscriber: DiagnosticsSubscriber) {
    subscribers.add(subscriber);
    subscriber([...events]);
    return () => {
      subscribers.delete(subscriber);
    };
  },

  getEvents() {
    return [...events];
  },

  clear() {
    events = [];
    writeStoredEvents();
    publish();
  },

  exportJson() {
    return JSON.stringify(events, null, 2);
  },
};
