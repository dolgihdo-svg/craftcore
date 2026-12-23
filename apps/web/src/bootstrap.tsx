import React from 'react';
import ReactDOM from 'react-dom/client';
import { Diagnostics } from './diagnostics';
import '@xterm/xterm/css/xterm.css';
import './styles.css';
import { EditionApp } from '@edition';

declare global {
  interface Window {
    __aiDevConsoleRoot?: ReactDOM.Root;
  }
}

class AppErrorBoundary extends React.Component<{ children: React.ReactNode }, { error?: Error }> {
  constructor(props: { children: React.ReactNode }) {
    super(props);
    this.state = {};
  }

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: React.ErrorInfo) {
    Diagnostics.log({
      category: 'ERROR',
      component: 'App',
      action: 'REACT_RENDER_ERROR',
      reason: 'fallback',
      message: error.message,
      details: { stack: error.stack, componentStack: info.componentStack },
    });
  }

  render() {
    if (this.state.error) {
      return (
        <div className="fatal-fallback">
          <h1>Frontend error</h1>
          <p>The UI hit a render error. Debug Mode may contain details from this browser session.</p>
          <pre>{this.state.error.message}</pre>
        </div>
      );
    }

    return this.props.children;
  }
}

const rootElement = document.getElementById('root')!;
const root = window.__aiDevConsoleRoot ?? ReactDOM.createRoot(rootElement);
window.__aiDevConsoleRoot = root;

root.render(
  <React.StrictMode>
    <AppErrorBoundary>
      <EditionApp />
    </AppErrorBoundary>
  </React.StrictMode>,
);
